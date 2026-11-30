#!/usr/bin/env python3
"""
Clark's Treehouse Installer
===========================

Installs and updates the Clark's Treehouse modpack (Minecraft + Fabric).

The pack lives on GitHub, so this installer never goes out of date:

  * pack.json in the GitHub repository lists the Minecraft version, the
    server, and the mods to fetch from Modrinth;
  * everything in the repository's files/ folder (your own mods, resource
    packs, default configs) is installed too - upload a jar there and every
    player gets it the next time they run the installer;
  * when pack.json says there's a newer installer, it downloads the new
    installer from the repository's installer/ folder and restarts itself.

It can install into:
  * the official Minecraft Launcher (adds Fabric and a profile),
  * a CurseForge profile, a Prism Launcher / MultiMC instance, a Modrinth App
    profile, or any folder you choose.

Re-running it updates the pack: new mods are added, updated ones replaced,
removed ones deleted. Mods the player added themselves are left alone.

Pure Python standard library - no pip installs needed. Python 3.8+.

Usage:
    python installer.py                    # window (falls back to text mode)
    python installer.py --nogui            # text mode
    python installer.py --check            # look everything up, install nothing
    python installer.py --manifest pack.json --files-dir files   # test a local copy
    python installer.py --help
"""

import argparse
import concurrent.futures
import datetime
import gzip
import hashlib
import json
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

# ---- where the pack lives --------------------------------------------------
GITHUB_OWNER = "brendan-code"
GITHUB_REPO = "clarks-treehouse-pack"
GITHUB_BRANCH = "main"

INSTALLER_VERSION = "2.0.0"
APP_NAME = "ClarkCraft"
APP_ID = "ClarksTreehouseInstaller"
EXE_NAME = "ClarkCraft.exe"

GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
USER_AGENT = f"clarks-treehouse-installer/{INSTALLER_VERSION} (python-urllib)"
MODRINTH_API = "https://api.modrinth.com/v2"
FABRIC_META = "https://meta.fabricmc.net/v2"

STATE_FILE = ".modpack-installer.json"
DOWNLOAD_WORKERS = 6

# Folders under files/ whose contents the installer owns: added, replaced and removed to match GitHub.
MANAGED_FOLDERS = ("mods", "resourcepacks", "shaderpacks")
# Anything else under files/ (config/, etc.) is a default: written once, then left to the player.

LAUNCHERS = [
    ("minecraft", "Minecraft Launcher (official)"),
    ("curseforge", "CurseForge"),
    ("prism", "Prism Launcher / MultiMC"),
    ("modrinth", "Modrinth App"),
    ("custom", "Other / choose a folder"),
]
LAUNCHER_HINTS = {
    "minecraft": "Installs Fabric and adds a profile to the Minecraft Launcher. "
                 "Your normal Minecraft is not touched.",
    "curseforge": "First, in CurseForge: Create Custom Profile > Minecraft 26.3 > Fabric, "
                  "name it Clark's Treehouse. Then pick it here.",
    "prism": "First, in Prism: Add Instance > Minecraft 26.3 > Fabric. Then pick it here.",
    "modrinth": "First, in the Modrinth App: Create new instance > Minecraft 26.3 > Fabric. "
                "Then pick it here.",
    "custom": "Pick the game folder that has (or should have) the mods folder in it. "
              "Make sure that launcher runs Minecraft 26.3 with Fabric.",
}


class InstallError(Exception):
    """A problem the user should see as a readable message."""


class NotFound(InstallError):
    """The server answered 404."""


class RateLimited(InstallError):
    """GitHub's hourly limit for anonymous requests was hit."""


def version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4]) or (0,)


def _norm(text):
    text = re.sub(r"\.(zip|jar)$", "", str(text).lower())
    return re.sub(r"[^a-z0-9]", "", text)


def pin_score(pinned, version, file):
    """How well a pinned string ('r5.10', 'ComplementaryReimagined_r5.10') matches a version."""
    p = _norm(pinned)
    best = 0
    for cand in (version["version_number"], version["id"], file["filename"]):
        c = _norm(cand)
        if not c:
            continue
        if c == p:
            return 1000
        if c in p or p in c:
            best = max(best, min(len(c), len(p)))
    return best


# --------------------------------------------------------------------------
# Networking helpers
# --------------------------------------------------------------------------

def _request(url, accept=None):
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    return urllib.request.Request(url, headers=headers)


def http_get(url, retries=3, accept=None):
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(_request(url, accept), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(f"Not found: {url}")
            if e.code in (403, 429) and "api.github.com" in url:
                raise RateLimited(
                    "GitHub says this network checked for updates too many times this hour "
                    "(it allows 60 an hour). Wait a bit and try again.")
            if attempt == retries - 1:
                raise InstallError(f"Server error {e.code} for {url}")
        except (urllib.error.URLError, OSError) as e:
            if attempt == retries - 1:
                raise InstallError(f"Couldn't reach {urllib.parse.urlparse(url).netloc} ({e}). "
                                   "Check your internet connection.")
        time.sleep(1.5 * (attempt + 1))


def get_json(url):
    return json.loads(http_get(url))


def git_blob_sha(data_or_path):
    """GitHub's file id: sha1 of 'blob <size>\\0' + contents."""
    if isinstance(data_or_path, (bytes, bytearray)):
        h = hashlib.sha1(b"blob %d\0" % len(data_or_path))
        h.update(data_or_path)
        return h.hexdigest()
    p = Path(data_or_path)
    h = hashlib.sha1(b"blob %d\0" % p.stat().st_size)
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def file_matches(path, sha1=None, sha512=None, gitsha=None):
    path = Path(path)
    if not path.is_file() or not (sha1 or sha512 or gitsha):
        return False
    if gitsha:
        return git_blob_sha(path) == gitsha.lower()
    h = hashlib.sha512() if sha512 else hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest() == (sha512 or sha1).lower()


def download(url, dest, sha1=None, sha512=None, gitsha=None, retries=3):
    """Download url -> dest, verifying hashes. Returns False if already up to date."""
    dest = Path(dest)
    if file_matches(dest, sha1, sha512, gitsha):
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    for attempt in range(retries):
        try:
            data = http_get(url, retries=1)
            if sha512 and hashlib.sha512(data).hexdigest() != sha512.lower() \
                    or (not sha512 and sha1 and hashlib.sha1(data).hexdigest() != sha1.lower()) \
                    or (gitsha and git_blob_sha(data) != gitsha.lower()):
                raise InstallError(f"Checksum mismatch for {dest.name} - the download may be corrupt.")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            return True
        except InstallError as e:
            tmp.unlink(missing_ok=True)
            if isinstance(e, NotFound) or "Checksum" in str(e) or attempt == retries - 1:
                raise
            time.sleep(2 * (attempt + 1))


# --------------------------------------------------------------------------
# The pack on GitHub
# --------------------------------------------------------------------------

class Remote:
    """One snapshot (commit) of the GitHub repository."""

    def __init__(self, commit, tree):
        self.commit = commit
        self.tree = tree  # path -> git blob sha

    @classmethod
    def fetch(cls):
        repo = f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
        try:
            commit = http_get(f"{repo}/commits/{GITHUB_BRANCH}",
                              accept="application/vnd.github.sha").decode().strip()
        except NotFound:
            raise InstallError(f"The pack's GitHub repository ({GITHUB_OWNER}/{GITHUB_REPO}) "
                               "wasn't found. It must exist and be public.")
        tree = get_json(f"{repo}/git/trees/{commit}?recursive=1")
        files = {e["path"]: e["sha"] for e in tree.get("tree", []) if e.get("type") == "blob"}
        if tree.get("truncated"):
            raise InstallError("The pack repository has too many files for GitHub to list.")
        return cls(commit, files)

    def url(self, path):
        # A commit id (not the branch) so every file comes from the same, freshly published version.
        return f"{GITHUB_RAW}/{GITHUB_OWNER}/{GITHUB_REPO}/{self.commit}/{urllib.parse.quote(path)}"

    def read(self, path):
        if path not in self.tree:
            raise InstallError(f"{path} is missing from the GitHub repository.")
        return http_get(self.url(path))


class LocalRemote:
    """Stands in for GitHub when testing with --manifest / --files-dir."""

    def __init__(self, manifest, files_dir=None, installer_dir=None):
        self.commit = "local"
        self.tree = {}
        self.paths = {}
        roots = [("pack.json", Path(manifest))]
        for prefix, base in (("files", files_dir), ("installer", installer_dir)):
            if base and Path(base).is_dir():
                for p in sorted(Path(base).rglob("*")):
                    if p.is_file():
                        roots.append((f"{prefix}/{p.relative_to(base).as_posix()}", p))
        for rel, p in roots:
            self.tree[rel] = git_blob_sha(p)
            self.paths[rel] = p

    def url(self, path):
        return self.paths[path].resolve().as_uri()

    def read(self, path):
        return self.paths[path].read_bytes()


def parse_pack(data, remote, source="pack.json"):
    try:
        data = json.loads(data)
    except json.JSONDecodeError as e:
        raise InstallError(f"{source} isn't valid JSON (line {e.lineno}): {e.msg}. "
                           "Fix it on GitHub - a missing comma or quote is the usual cause.")
    for key in ("name", "minecraft"):
        if not data.get(key):
            raise InstallError(f'{source} is missing "{key}".')
    loader = str(data.get("loader", "fabric")).lower()
    if loader != "fabric":
        raise InstallError("This installer only supports Fabric packs.")

    mods, components = [], {}
    for entry in data.get("mods", []):
        entry = {"modrinth": entry} if isinstance(entry, str) else dict(entry)
        cid = str(entry.get("id") or slugify(str(entry.get("name") or entry.get("modrinth")
                                                 or entry.get("github") or entry.get("sha1") or "mod")))
        kind = str(entry.get("type", "mod"))
        entry["_id"] = cid
        mods.append(entry)
        components[cid] = {
            "id": cid, "name": entry.get("name") or cid, "kind": kind,
            "required": bool(entry.get("required")), "requires": [str(r) for r in entry.get("requires", [])],
            "description": entry.get("description", ""), "group": entry.get("group", "Other"),
            "default": entry.get("default", True) is not False,
        }
    for cid, name, key in ((PACKS_ID, "Resource packs", "resourcepacks_require"),
                           (SHADERS_ID, "Shaders", "shaders_require")):
        components[cid] = {"id": cid, "name": name, "kind": "category", "required": False,
                           "requires": [str(r) for r in data.get(key, [])], "description": "",
                           "group": "", "default": True}
    github_entries = [(str(m["github"]).strip("/"), m["_id"]) for m in mods if m.get("github")]

    repo_files = []
    for path, sha in sorted(remote.tree.items()):
        if not path.startswith("files/"):
            continue
        rel = path[len("files/"):]
        name = rel.rsplit("/", 1)[-1]
        top = rel.split("/", 1)[0] if "/" in rel else ""
        if not top or name.startswith(".") or (top in MANAGED_FOLDERS and name.lower().endswith((".txt", ".md"))):
            continue  # placeholders and notes
        component = next((cid for prefix, cid in github_entries if rel.startswith(prefix)), None)
        repo_files.append({"path": rel, "url": remote.url(path), "gitsha": sha, "label": name,
                           "managed": top in MANAGED_FOLDERS, "repo": True, "component": component})
    return {
        "name": data["name"],
        "id": data.get("id") or slugify(data["name"]),
        "version": str(data.get("version", "")),
        "minecraft": str(data["minecraft"]),
        "loader": loader,
        "loader_version": data.get("loader_version") or None,
        "memory_gb": data.get("memory_gb"),
        "mods": mods,
        "components": components,
        "repo_files": repo_files,
        "enable": [str(x) for x in data.get("enable", [])],
        "servers": data.get("servers", []),
        "migrate_from": data.get("migrate_from", []),
        "installer": data.get("installer", {}) or {},
    }


# --------------------------------------------------------------------------
# Optional mods, resource packs and shaders
# --------------------------------------------------------------------------

PACKS_ID = "@resourcepacks"
SHADERS_ID = "@shaders"


def _names(comps):
    names = [c["name"] for c in comps]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


class Selection:
    """Which optional parts a player wants, kept consistent with what each part needs."""

    def __init__(self, pack, choices=None):
        self.comps = pack["components"]
        self.locked = self._closure([c for c, v in self.comps.items() if v["required"]], self._needs)
        choices = choices or {}
        self.on = {}
        for cid, comp in self.comps.items():
            self.on[cid] = True if cid in self.locked else bool(choices.get(cid, comp["default"]))
        # Something switched on whose requirement is off (old saved choices, a new pack line): switch it off.
        changed = True
        while changed:
            changed = False
            for cid in self.comps:
                if self.on[cid] and any(not self.on[r] for r in self._needs(cid)):
                    self.on[cid] = False
                    changed = True

    def _needs(self, cid):
        return [r for r in self.comps[cid]["requires"] if r in self.comps]

    def _needed_by(self, cid):
        return [c for c in self.comps if cid in self.comps[c]["requires"]]

    @staticmethod
    def _closure(start, step):
        seen, todo = set(start), list(start)
        while todo:
            for nxt in step(todo.pop()):
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        return seen

    def optional_mods(self):
        return [c for c in self.comps.values() if c["kind"] == "mod"]

    def locked_reason(self, cid):
        if cid not in self.locked:
            return ""
        if self.comps[cid]["required"]:
            return "needed to join the server"
        users = [self.comps[c] for c in self.comps if cid in self.comps[c]["requires"] and c in self.locked]
        return f"needed by {_names(users)}" if users else "needed"

    def set(self, cid, value):
        """Switch one part on or off. Returns a sentence about anything else that had to change."""
        comp = self.comps[cid]
        if not value and cid in self.locked:
            self.on[cid] = True
            return f"{comp['name']} can't be turned off: it's {self.locked_reason(cid)}."
        self.on[cid] = value
        if value:
            reach = self._closure([cid], self._needs)
            extra = [c for c in self.comps if c in reach and c != cid and not self.on[c]]
            for c in extra:
                self.on[c] = True
            return f"Also turned on {_names([self.comps[c] for c in extra])} (needed by {comp['name']})." \
                if extra else ""
        reach = self._closure([cid], self._needed_by)
        extra = [c for c in self.comps if c in reach and c != cid and self.on[c]]
        for c in extra:
            self.on[c] = False
        if not extra:
            return ""
        return f"Also turned off {_names([self.comps[c] for c in extra])}: " \
               f"{'they need' if len(extra) > 1 else 'it needs'} {comp['name']}."

    def wants(self, cid=None, path=None):
        """Should a file belonging to this part (and in this folder) be installed?"""
        if cid and cid in self.on and not self.on[cid]:
            return False
        if path:
            top = path.split("/", 1)[0]
            if top == "resourcepacks" and not self.on.get(PACKS_ID, True):
                return False
            if top == "shaderpacks" and not self.on.get(SHADERS_ID, True):
                return False
        return True

    def choices(self):
        return {c: v for c, v in self.on.items() if c not in self.locked}

    def used_by(self, cid):
        """Names of the other mods that need this one (for library descriptions)."""
        return _names([self.comps[c] for c in self.comps
                       if cid in self.comps[c]["requires"] and self.comps[c]["kind"] == "mod"])

    def mods_label(self):
        mods = self.optional_mods()
        return f"Mods: {sum(1 for c in mods if self.on[c['id']])} of {len(mods)}"


# --------------------------------------------------------------------------
# Updating the installer itself
# --------------------------------------------------------------------------

def running_file():
    return Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()


def self_update_info(pack, remote):
    """(version, repo path) when the repository has a newer installer for how we're running, else None."""
    newest = str(pack["installer"].get("version", ""))
    if not newest or version_tuple(newest) <= version_tuple(INSTALLER_VERSION):
        return None
    if getattr(sys, "frozen", False):
        name = pack["installer"].get("exe", EXE_NAME)
    else:
        name = "installer.py"
    path = f"installer/{name}"
    if path not in remote.tree:
        return None
    return newest, path


def apply_self_update(remote, path, log=print):
    """Downloads the new installer over this one. Returns the path to start."""
    me = running_file()
    data = remote.read(path)
    if git_blob_sha(data) != remote.tree[path]:
        raise InstallError("The new installer download was corrupt. Try again.")
    new = me.with_name(me.name + ".new")
    new.write_bytes(data)
    old = me.with_name(me.name + ".old")
    old.unlink(missing_ok=True)
    os.replace(me, old)      # Windows allows renaming a running .exe, not overwriting it
    os.replace(new, me)
    if not sys.platform.startswith("win"):
        me.chmod(0o755)
    log(f"Updated the installer to {path.rsplit('/', 1)[-1]}.")
    return me


def relaunch(me, args):
    if getattr(sys, "frozen", False):
        cmd = [str(me)]
    else:
        cmd = [sys.executable, str(me)]
    subprocess.Popen(cmd + [a for a in args if a != "--updated"] + ["--updated"],
                     close_fds=True, cwd=str(me.parent))


def cleanup_old_installer():
    old = running_file().with_name(running_file().name + ".old")
    for _ in range(10):
        try:
            old.unlink(missing_ok=True)
            return
        except OSError:  # the old copy may still be closing
            time.sleep(0.5)


# --------------------------------------------------------------------------
# Paths, launchers and remembered settings
# --------------------------------------------------------------------------

def default_minecraft_dir():
    system = platform.system()
    if system == "Windows":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / ".minecraft"
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "minecraft"
    return Path.home() / ".minecraft"


def _data_dirs():
    """Roaming app-data, macOS Application Support, Linux ~/.local/share."""
    system = platform.system()
    if system == "Windows":
        return [Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))]
    if system == "Darwin":
        return [Path.home() / "Library" / "Application Support"]
    return [Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")),
            Path.home() / ".var" / "app" / "org.prismlauncher.PrismLauncher" / "data"]


def launcher_roots(kind):
    if kind == "curseforge":
        roots = [Path.home() / "curseforge" / "minecraft" / "Instances",
                 Path.home() / "Documents" / "curseforge" / "minecraft" / "Instances"]
        roots += [d / "curseforge" / "minecraft" / "Instances" for d in _data_dirs()]
        return roots
    if kind == "prism":
        names = ("PrismLauncher", "prismlauncher", "PolyMC", "polymc", "MultiMC")
        return [d / n / "instances" for d in _data_dirs() for n in names]
    if kind == "modrinth":
        names = ("ModrinthApp", "com.modrinth.theseus")
        return [d / n / "profiles" for d in _data_dirs() for n in names]
    return []


def _instance_name(kind, folder):
    try:
        if kind == "curseforge":
            data = json.loads((folder / "minecraftinstance.json").read_text(encoding="utf-8-sig"))
            return data.get("name") or folder.name
        if kind == "prism":
            for line in (folder / "instance.cfg").read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("name="):
                    return line[5:].strip() or folder.name
    except (OSError, ValueError):
        pass
    return folder.name


def find_instances(kind):
    """[(display name, folder)] for a launcher's instances / profiles."""
    out, seen = [], set()
    for root in launcher_roots(kind):
        if not root.is_dir():
            continue
        for d in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if not d.is_dir() or d.name.startswith((".", "_")) or d.resolve() in seen:
                continue
            if kind == "prism" and not (d / "instance.cfg").is_file():
                continue
            seen.add(d.resolve())
            out.append((_instance_name(kind, d), d))
    return out


def game_dir_for(kind, folder):
    """The folder that holds mods/ for an instance."""
    folder = Path(folder).expanduser()
    if kind == "prism":
        for sub in ("minecraft", ".minecraft"):
            if (folder / sub).is_dir():
                return folder / sub
        if (folder / "instance.cfg").is_file():
            return folder / "minecraft"
    return folder


def check_instance(kind, folder, pack):
    """Warnings (strings) if an instance isn't set up for the pack's Minecraft version / Fabric."""
    warnings = []
    mc = pack["minecraft"]
    try:
        if kind == "curseforge":
            data = json.loads((Path(folder) / "minecraftinstance.json").read_text(encoding="utf-8-sig"))
            game = str(data.get("gameVersion", ""))
            loader = str((data.get("baseModLoader") or {}).get("name", ""))
            if game and game != mc:
                warnings.append(f"This CurseForge profile is for Minecraft {game}, not {mc}.")
            if loader and "fabric" not in loader.lower():
                warnings.append(f"This CurseForge profile uses {loader}, not Fabric.")
        elif kind == "prism":
            data = json.loads((Path(folder) / "mmc-pack.json").read_text(encoding="utf-8"))
            comps = {c.get("uid"): c.get("version") for c in data.get("components", [])}
            if comps.get("net.minecraft") and comps["net.minecraft"] != mc:
                warnings.append(f"This instance is for Minecraft {comps['net.minecraft']}, not {mc}.")
            if "net.fabricmc.fabric-loader" not in comps:
                warnings.append("This instance doesn't have Fabric. Edit it > Version > Install Fabric.")
    except (OSError, ValueError):
        pass
    return warnings


def settings_path():
    return _data_dirs()[0] / APP_ID / "settings.json"


def load_settings():
    try:
        return json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    try:
        p = settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    except OSError:
        pass


def safe_join(base, relative):
    """Join a relative path onto base, refusing anything that escapes base."""
    relative = str(relative).replace("\\", "/")
    target = (base / relative).resolve()
    base_resolved = base.resolve()
    if target != base_resolved and base_resolved not in target.parents:
        raise InstallError(f"Refusing to write outside the pack folder: {relative}")
    return target


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "modpack"


def fabric_mod_id(path):
    try:
        with zipfile.ZipFile(path) as z:
            return json.loads(z.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)["id"]
    except Exception:
        return None


# --------------------------------------------------------------------------
# servers.dat (Minecraft's multiplayer list, stored as uncompressed NBT)
# --------------------------------------------------------------------------

TAG_END, TAG_BYTE, TAG_STRING, TAG_LIST, TAG_COMPOUND = 0, 1, 8, 9, 10
_FIXED = {1: ">b", 2: ">h", 3: ">i", 4: ">q", 5: ">f", 6: ">d"}


def _nbt_read(buf, pos, tag):
    if tag in _FIXED:
        fmt = _FIXED[tag]
        return struct.unpack_from(fmt, buf, pos)[0], pos + struct.calcsize(fmt)
    if tag in (7, 11, 12):  # byte / int / long arrays
        (n,), pos = struct.unpack_from(">i", buf, pos), pos + 4
        size = {7: 1, 11: 4, 12: 8}[tag]
        return bytes(buf[pos:pos + n * size]), pos + n * size
    if tag == TAG_STRING:
        (n,), pos = struct.unpack_from(">H", buf, pos), pos + 2
        return buf[pos:pos + n].decode("utf-8", "replace"), pos + n
    if tag == TAG_LIST:
        item = buf[pos]
        (n,) = struct.unpack_from(">i", buf, pos + 1)
        pos += 5
        items = []
        for _ in range(n):
            v, pos = _nbt_read(buf, pos, item)
            items.append(v)
        return (item, items), pos
    if tag == TAG_COMPOUND:
        out = {}
        while True:
            t = buf[pos]
            pos += 1
            if t == TAG_END:
                return out, pos
            (n,) = struct.unpack_from(">H", buf, pos)
            name = buf[pos + 2:pos + 2 + n].decode("utf-8", "replace")
            pos += 2 + n
            v, pos = _nbt_read(buf, pos, t)
            out[name] = (t, v)
    raise ValueError(f"unknown NBT tag {tag}")


def _nbt_write(tag, value):
    if tag in _FIXED:
        return struct.pack(_FIXED[tag], value)
    if tag in (7, 11, 12):
        size = {7: 1, 11: 4, 12: 8}[tag]
        return struct.pack(">i", len(value) // size) + value
    if tag == TAG_STRING:
        b = value.encode("utf-8")
        return struct.pack(">H", len(b)) + b
    if tag == TAG_LIST:
        item, items = value
        return bytes([item]) + struct.pack(">i", len(items)) + b"".join(_nbt_write(item, v) for v in items)
    if tag == TAG_COMPOUND:
        out = b""
        for name, (t, v) in value.items():
            nb = name.encode("utf-8")
            out += bytes([t]) + struct.pack(">H", len(nb)) + nb + _nbt_write(t, v)
        return out + bytes([TAG_END])
    raise ValueError(f"unknown NBT tag {tag}")


def read_servers_dat(path):
    """Returns the root compound, or an empty one if the file is missing/unreadable."""
    try:
        data = path.read_bytes()
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        if data[0] != TAG_COMPOUND:
            raise ValueError
        (n,) = struct.unpack_from(">H", data, 1)
        root, _ = _nbt_read(data, 3 + n, TAG_COMPOUND)
        return root
    except (OSError, ValueError, IndexError, struct.error):
        return {}


def write_servers_dat(path, root):
    data = bytes([TAG_COMPOUND]) + struct.pack(">H", 0) + _nbt_write(TAG_COMPOUND, root)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def server_entries(pack):
    out = []
    for s in pack.get("servers", []) or []:
        if isinstance(s, str):
            s = {"ip": s}
        ip = str(s.get("ip", "")).strip()
        if ip:
            out.append({"name": s.get("name") or pack["name"], "ip": ip})
    return out


# --------------------------------------------------------------------------
# Minecraft Launcher profiles
# --------------------------------------------------------------------------

def profile_files(mc_dir):
    files = [mc_dir / "launcher_profiles.json"]
    store = mc_dir / "launcher_profiles_microsoft_store.json"
    if store.exists():
        files.append(store)
    return files


def ensure_launcher_profiles(mc_dir):
    p = mc_dir / "launcher_profiles.json"
    if not p.exists():
        p.write_text(json.dumps({"profiles": {}, "settings": {}, "version": 3}, indent=2))


def _edit_profiles(mc_dir, change):
    for path in profile_files(mc_dir):
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except json.JSONDecodeError:
            data = {}
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        change(data.setdefault("profiles", {}))
        data.setdefault("version", 3)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, path)


def write_launcher_profile(mc_dir, pack, version_id, game_dir):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def change(profiles):
        old = profiles.get(pack["id"], {})
        profile = {
            "name": pack["name"],
            "type": "custom",
            "created": old.get("created", now),
            "lastUsed": now,
            "lastVersionId": version_id,
            "gameDir": str(game_dir),
            "icon": old.get("icon", "Crafting_Table"),
        }
        if pack.get("memory_gb"):
            profile["javaArgs"] = f"-Xmx{int(pack['memory_gb'])}G -Xms{max(1, int(pack['memory_gb']) // 2)}G"
        elif "javaArgs" in old:
            profile["javaArgs"] = old["javaArgs"]
        profiles[pack["id"]] = profile

    _edit_profiles(mc_dir, change)


def remove_launcher_profile(mc_dir, profile_id):
    _edit_profiles(mc_dir, lambda profiles: profiles.pop(profile_id, None))


# --------------------------------------------------------------------------
# The installer
# --------------------------------------------------------------------------

class Target:
    """Where the pack goes."""

    def __init__(self, kind, folder=None, mc_dir=None, make_profile=True):
        self.kind = kind
        self.mc_dir = Path(mc_dir).expanduser() if mc_dir else default_minecraft_dir()
        self.folder = Path(folder).expanduser() if folder else None
        self.make_profile = make_profile and kind == "minecraft"

    def game_dir(self, pack):
        if self.kind == "minecraft":
            return self.mc_dir / "modpacks" / pack["id"]
        if not self.folder:
            raise InstallError("Pick where to install the pack first.")
        return game_dir_for(self.kind, self.folder)

    def describe(self):
        return dict(LAUNCHERS).get(self.kind, self.kind)


class Installer:
    def __init__(self, pack, target, log=print, progress=None, selection=None):
        self.pack = pack
        self.target = target
        self.selection = selection or Selection(pack)
        self.game_dir = target.game_dir(pack)
        self.log = log
        self.progress = progress or (lambda done, total: None)

    # ---- main flow --------------------------------------------------------

    def run(self):
        p, t = self.pack, self.target
        self.log(f"Installing {p['name']} {p['version']}".rstrip())
        self.log(f"Minecraft {p['minecraft']} with Fabric  -  {t.describe()}")

        if t.kind == "minecraft":
            self.migrate_old_pack()
        else:
            if not (t.folder and t.folder.is_dir()):
                raise InstallError(f"That folder doesn't exist: {t.folder}")
            for w in check_instance(t.kind, t.folder, p):
                self.log(f"  ! {w}")
        self.log(f"Pack folder: {self.game_dir}\n")
        self.game_dir.mkdir(parents=True, exist_ok=True)

        version_id = None
        if t.kind == "minecraft":
            t.mc_dir.mkdir(parents=True, exist_ok=True)
            ensure_launcher_profiles(t.mc_dir)
            version_id = self.install_loader()

        files = self.resolve_files()
        self.download_all(files)
        files = self.drop_duplicate_mods(files)
        self.import_player_settings()
        previous = self.cleanup_old(files)
        self.enable_packs(files, previous)
        self.add_servers()

        if t.make_profile:
            write_launcher_profile(t.mc_dir, p, version_id, self.game_dir)
            self.log(f'\nAdded "{p["name"]}" to the Minecraft Launcher.')
        self.log("\nAll done! " + self.play_hint())
        return version_id

    def play_hint(self):
        name = self.pack["name"]
        return {
            "minecraft": f'Open the Minecraft Launcher, pick the "{name}" profile next to the Play button, and hit Play.',
            "curseforge": "Open CurseForge and play that profile.",
            "prism": "Open Prism Launcher and launch that instance.",
            "modrinth": "Open the Modrinth App and play that instance.",
        }.get(self.target.kind, "Start Minecraft from that launcher.")

    def migrate_old_pack(self):
        """Moves an install made by the old installer (under another pack id) to this pack's folder."""
        mc_dir = self.target.mc_dir
        for old_id in self.pack.get("migrate_from", []):
            old = mc_dir / "modpacks" / str(old_id)
            if old_id == self.pack["id"] or not old.is_dir():
                continue
            if not self.game_dir.exists():
                os.replace(old, self.game_dir)
                self.log(f"Moved your existing install from modpacks/{old_id} (worlds and settings kept).")
            remove_launcher_profile(mc_dir, str(old_id))

    # ---- mod loader -------------------------------------------------------

    def install_loader(self):
        mc, ver = self.pack["minecraft"], self.pack["loader_version"]
        self.log("Setting up Fabric...")
        if not ver:
            versions = get_json(f"{FABRIC_META}/versions/loader/{urllib.parse.quote(mc)}")
            if not versions:
                raise InstallError(f"Fabric doesn't support Minecraft {mc} yet.")
            stable = [v for v in versions if v["loader"].get("stable")]
            ver = (stable or versions)[0]["loader"]["version"]
        profile = get_json(f"{FABRIC_META}/versions/loader/{urllib.parse.quote(mc)}/{urllib.parse.quote(ver)}/profile/json")
        vid = profile["id"]
        vdir = self.target.mc_dir / "versions" / vid
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / f"{vid}.json").write_text(json.dumps(profile, indent=2))
        jar = vdir / f"{vid}.jar"
        if not jar.exists():
            jar.write_bytes(b"")  # the launcher expects a jar to exist; the real one is inherited
        self.log(f"  + Fabric loader {ver}")
        return vid

    # ---- mods -------------------------------------------------------------

    def _pick_version(self, project_id, loaders, pinned=None, any_game_version=False):
        params = {"loaders": json.dumps(loaders)}
        if not pinned and not any_game_version:
            params["game_versions"] = json.dumps([self.pack["minecraft"]])
        versions = get_json(f"{MODRINTH_API}/project/{project_id}/version?{urllib.parse.urlencode(params)}")
        if not versions:
            return None, None

        def primary(v):
            return next((f for f in v["files"] if f.get("primary")), v["files"][0])

        if pinned:
            scored = [(pin_score(pinned, v, primary(v)), i, v) for i, v in enumerate(versions)]
            scored = [s for s in scored if s[0] > 0]
            if not scored:
                return None, None
            best = max(scored, key=lambda s: (s[0], -s[1]))[2]
            return best, primary(best)
        releases = [v for v in versions if v.get("version_type") == "release"]
        version = (releases or versions)[0]
        return version, primary(version)

    @staticmethod
    def _folder_for(ptype):
        if ptype == "resourcepack":
            return "resourcepacks", ["minecraft"]
        if ptype == "shader":
            return "shaderpacks", ["iris", "optifine", "canvas", "vanilla"]
        if ptype == "mod":
            return "mods", ["fabric"]
        return None, None

    def resolve_files(self):
        out = []
        sel = self.selection
        repo = [f for f in self.pack.get("repo_files", []) if sel.wants(f.get("component"), f["path"])]
        if repo:
            self.log(f"\nFiles from the pack's GitHub folder:")
            for f in repo:
                out.append(dict(f, explicit=True))
                self.log(f"  + {f['path']}" + ("" if f["managed"] else "  (default, only if missing)"))

        mods = self.pack.get("mods", [])
        if not mods:
            return out
        self.log("\nFinding mods on Modrinth...")
        todo = []
        skipped = []
        for entry in mods:
            if isinstance(entry, str):
                entry = {"modrinth": entry}
            folder = {"resourcepack": "resourcepacks", "shader": "shaderpacks"}.get(entry.get("type"), "mods")
            if not sel.wants(entry.get("_id"), folder):
                skipped.append(entry.get("name") or entry.get("_id"))
                continue
            if "github" in entry:
                continue  # its files come from files/ on GitHub
            if "url" in entry:
                name = entry.get("filename") or urllib.parse.unquote(
                    Path(urllib.parse.urlparse(entry["url"]).path).name)
                out.append({"path": f"{entry.get('folder', 'mods')}/{name}", "url": entry["url"],
                            "sha1": entry.get("sha1"), "sha512": entry.get("sha512"), "label": name,
                            "enable": entry.get("enable"), "managed": True, "explicit": True})
                self.log(f"  + {name} (direct link)")
            elif "modrinth" in entry:
                todo.append({"kind": "slug", "ref": entry["modrinth"], "pinned": entry.get("version"),
                             "explicit": True, "entry": entry})
            elif "sha1" in entry:
                todo.append({"kind": "sha1", "ref": entry["sha1"], "pinned": None,
                             "explicit": True, "entry": entry})
            else:
                raise InstallError(f"Don't know how to install this pack.json entry: {entry}")

        if skipped:
            self.log("  (not installing, by your choice: " + ", ".join(skipped) + ")")
        seen, problems = set(), []
        while todo:
            item = todo.pop(0)
            entry, explicit = item["entry"], item["explicit"]
            label_hint = entry.get("name") or item["ref"]

            if item["kind"] == "sha1":
                try:
                    version = get_json(f"{MODRINTH_API}/version_file/{item['ref']}?algorithm=sha1")
                except NotFound:
                    problems.append(f"{label_hint}: that exact file isn't on Modrinth. Upload the jar to "
                                    "files/mods on GitHub instead and remove this entry from pack.json.")
                    continue
                file = next((f for f in version["files"] if f["hashes"].get("sha1") == item["ref"]),
                            version["files"][0])
                project = get_json(f"{MODRINTH_API}/project/{version['project_id']}")
            else:
                try:
                    project = get_json(f"{MODRINTH_API}/project/{urllib.parse.quote(item['ref'])}")
                except NotFound:
                    problems.append(f'"{item["ref"]}" isn\'t a Modrinth project (check the name in its URL).')
                    continue
                version = file = None

            if project["id"] in seen:
                continue
            seen.add(project["id"])

            ptype = project.get("project_type", "mod")
            folder, loaders = self._folder_for(ptype)
            if not folder:
                self.log(f"  ! skipped {project['title']} ({ptype}s aren't supported)")
                continue
            if not sel.wants(path=folder):
                self.log(f"  (not installing {project['title']}, by your choice)")
                continue

            note = ""
            if version is None:
                version, file = self._pick_version(project["id"], loaders, item["pinned"])
                if version is None and ptype != "mod" and not item["pinned"]:
                    version, file = self._pick_version(project["id"], loaders, any_game_version=True)
                    note = "  (not tagged for this MC version)"
            if version is None:
                what = f"version '{item['pinned']}'" if item["pinned"] else \
                    f"a version for Minecraft {self.pack['minecraft']} / Fabric"
                msg = f"{project['title']} has no {what} on Modrinth."
                if explicit:
                    problems.append(msg)
                else:
                    self.log(f"  ! skipped dependency: {msg}")
                continue

            out.append({"path": f"{folder}/{file['filename']}", "url": file["url"],
                        "sha1": file["hashes"].get("sha1"), "sha512": file["hashes"].get("sha512"),
                        "label": f"{project['title']} {version['version_number']}",
                        "enable": entry.get("enable"), "managed": True, "explicit": explicit})
            self.log(f"  + {project['title']} {version['version_number']}"
                     + ("" if explicit else "  (required by another mod)") + note)
            for dep in version.get("dependencies", []):
                if dep.get("dependency_type") == "required" and dep.get("project_id"):
                    todo.append({"kind": "slug", "ref": dep["project_id"], "pinned": None,
                                 "explicit": False, "entry": {}})

        if problems:
            raise InstallError("Some mods couldn't be found:\n  - " + "\n  - ".join(problems))
        return out

    def _fetch(self, f):
        dest = safe_join(self.game_dir, f["path"])
        if not f.get("managed", True) and dest.exists():
            return False  # a default config the player may have changed
        return download(f["url"], dest, f.get("sha1"), f.get("sha512"), f.get("gitsha"))

    def download_all(self, files):
        total = len(files)
        if not total:
            return
        self.log(f"\nDownloading {total} files...")
        self.progress(0, total)
        done = 0
        with concurrent.futures.ThreadPoolExecutor(DOWNLOAD_WORKERS) as pool:
            futures = {pool.submit(self._fetch, f): f for f in files}
            for fut in concurrent.futures.as_completed(futures):
                f = futures[fut]
                fresh = fut.result()
                done += 1
                self.progress(done, total)
                self.log(f"  [{done}/{total}] {f['label']}" + ("" if fresh else "  (up to date)"))

    def drop_duplicate_mods(self, files):
        """Two jars of the same mod crash Fabric. Keep the pack's copy.

        Auto-added dependencies lose to jars the pack lists, and older copies the player
        dropped in by hand are moved to mods-replaced/ (not deleted)."""
        ours = {safe_join(self.game_dir, f["path"]): f for f in files if f["path"].startswith("mods/")}
        mods_dir = self.game_dir / "mods"
        by_id = {}
        for jar in sorted(mods_dir.glob("*.jar")) if mods_dir.is_dir() else []:
            mod_id = fabric_mod_id(jar)
            if mod_id:
                by_id.setdefault(mod_id, []).append(jar.resolve())
        drop = []
        for mod_id, jars in by_id.items():
            mine = [j for j in jars if j in ours]
            if not mine or len(jars) < 2:
                continue
            mine.sort(key=lambda j: ours[j].get("explicit", True), reverse=True)
            keep = mine[0]
            for jar in jars:
                if jar == keep:
                    continue
                if jar in ours:
                    drop.append(ours[jar])
                    jar.unlink(missing_ok=True)
                    self.log(f"  - removed duplicate {jar.name} (keeping {keep.name})")
                else:
                    parked = self.game_dir / "mods-replaced"
                    parked.mkdir(exist_ok=True)
                    os.replace(jar, parked / jar.name)
                    self.log(f"  - moved your older copy {jar.name} to mods-replaced/ (the pack has {keep.name})")
        return [f for f in files if f not in drop]

    # ---- turning shader / resource packs on ------------------------------

    def enable_packs(self, files, previous):
        """Switch on packs marked to enable, without overriding a player's own choices."""
        wanted = set(self.pack.get("enable", []))
        prev_rp = {Path(p).name for p in previous if p.startswith("resourcepacks/")}
        prev_sp = {Path(p).name for p in previous if p.startswith("shaderpacks/")}

        def on(f, folder):
            name = Path(f["path"]).name
            return f["path"].startswith(folder + "/") and (f.get("enable") or name in wanted)

        packs = [Path(f["path"]).name for f in files if on(f, "resourcepacks")]
        shaders = [Path(f["path"]).name for f in files if on(f, "shaderpacks")]

        if packs or (prev_rp and (self.game_dir / "options.txt").exists()):
            opts = self.game_dir / "options.txt"
            lines = opts.read_text(encoding="utf-8").splitlines() if opts.exists() else []

            def update(key, base):
                idx = next((i for i, l in enumerate(lines) if l.startswith(key + ":")), None)
                try:
                    current = json.loads(lines[idx].split(":", 1)[1]) if idx is not None else list(base)
                except json.JSONDecodeError:
                    current = list(base)
                current = [p for p in current if not (p.startswith("file/") and p[5:] in prev_rp and p[5:] not in packs)]
                for name in packs:
                    if f"file/{name}" not in current:
                        current.append(f"file/{name}")
                line = f"{key}:{json.dumps(current, separators=(',', ':'))}"
                if idx is None:
                    lines.append(line)
                else:
                    lines[idx] = line

            update("resourcePacks", ["vanilla"])
            update("incompatibleResourcePacks", [])
            opts.write_text("\n".join(lines) + "\n", encoding="utf-8")
            if packs:
                self.log("  turned on resource pack: " + ", ".join(packs))

        if shaders:
            cfg = self.game_dir / "config" / "iris.properties"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            lines = cfg.read_text(encoding="utf-8").splitlines() if cfg.exists() else []
            props = {l.split("=", 1)[0]: i for i, l in enumerate(lines) if "=" in l and not l.startswith("#")}
            current = lines[props["shaderPack"]].split("=", 1)[1] if "shaderPack" in props else ""
            if not current or current in prev_sp or current == shaders[0]:
                for key, value in (("shaderPack", shaders[0]), ("enableShaders", "true")):
                    if key in props:
                        lines[props[key]] = f"{key}={value}"
                    else:
                        lines.append(f"{key}={value}")
                cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
                self.log(f"  turned on shader: {shaders[0]}")
        else:
            # The pack's shader was removed (or shaders were unticked): switch shaders off cleanly.
            cfg = self.game_dir / "config" / "iris.properties"
            if prev_sp and cfg.exists():
                lines = cfg.read_text(encoding="utf-8").splitlines()
                current = next((l.split("=", 1)[1] for l in lines if l.startswith("shaderPack=")), "")
                if current in prev_sp:
                    lines = [l for l in lines if not l.startswith(("shaderPack=", "enableShaders="))]
                    lines.append("enableShaders=false")
                    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    self.log("  turned shaders off")

    def add_servers(self):
        """Put the pack's servers at the top of the Multiplayer list, keeping players' own servers."""
        wanted = server_entries(self.pack)
        state_path = self.game_dir / STATE_FILE
        try:
            state = json.loads(state_path.read_text()) if state_path.exists() else {}
        except ValueError:
            state = {}
        ours_before = {ip.lower() for ip in state.get("servers", [])}
        if not wanted and not ours_before:
            return

        path = self.game_dir / "servers.dat"
        if path.exists():
            shutil.copy2(path, path.with_name("servers.dat.bak"))
        root = read_servers_dat(path)
        _, existing = root.get("servers", (TAG_LIST, (TAG_COMPOUND, [])))
        existing = existing[1] if existing else []
        wanted_ips = {w["ip"].lower() for w in wanted}

        def ip_of(entry):
            return str(entry.get("ip", (TAG_STRING, ""))[1]).lower()

        kept = [e for e in existing if ip_of(e) not in wanted_ips and ip_of(e) not in ours_before]
        old_by_ip = {ip_of(e): e for e in existing}
        ours = []
        for w in wanted:
            entry = dict(old_by_ip.get(w["ip"].lower(), {}))
            entry["name"] = (TAG_STRING, w["name"])
            entry["ip"] = (TAG_STRING, w["ip"])
            ours.append(entry)
        root["servers"] = (TAG_LIST, (TAG_COMPOUND, ours + kept))
        write_servers_dat(path, root)

        state["servers"] = [w["ip"] for w in wanted]
        state_path.write_text(json.dumps(state, indent=2))
        for w in wanted:
            self.log(f"  added server to Multiplayer: {w['name']} ({w['ip']})")

    # ---- dry run ----------------------------------------------------------

    def check(self):
        """Resolve everything without writing anything. Returns the file list."""
        p = self.pack
        self.log(f"Checking {p['name']} for Minecraft {p['minecraft']} / Fabric...")
        vs = get_json(f"{FABRIC_META}/versions/loader/{urllib.parse.quote(p['minecraft'])}")
        if not vs:
            raise InstallError(f"Fabric doesn't support Minecraft {p['minecraft']}.")
        files = self.resolve_files()
        for sv in server_entries(p):
            self.log(f"  server in Multiplayer list: {sv['name']} ({sv['ip']})")
        for name in p.get("enable", []):
            if not any(Path(f["path"]).name == name for f in files):
                self.log(f'  ! "enable" lists {name}, but no file has that name.')
        self.log(f"\nEverything resolved - {len(files)} files. The pack is ready.")
        return files

    def import_player_settings(self):
        """First install only: start from the player's normal Minecraft settings (keybinds, video...)."""
        src = self.target.mc_dir / "options.txt"
        dest = self.game_dir / "options.txt"
        if dest.exists() or not src.is_file() or src.resolve() == dest.resolve():
            return
        shutil.copy2(src, dest)
        self.log("\nCopied your keybinds and settings from normal Minecraft.")

    def cleanup_old(self, files):
        """Deletes files an earlier run installed that the pack no longer has."""
        state_path = self.game_dir / STATE_FILE
        new = sorted({f["path"].replace("\\", "/") for f in files if f.get("managed", True)})
        try:
            state = json.loads(state_path.read_text()) if state_path.exists() else {}
        except json.JSONDecodeError:
            state = {}
        old = state.get("files", [])
        for rel in [p for p in old if p not in new]:
            try:
                target = safe_join(self.game_dir, rel)
            except InstallError:
                continue
            if target.is_file():
                target.unlink()
                self.log(f"  - removed {Path(rel).name} (no longer in the pack)")
        state.update({"pack": self.pack["id"], "version": self.pack["version"], "files": new,
                      "installed": datetime.datetime.now().isoformat(timespec="seconds")})
        state_path.write_text(json.dumps(state, indent=2))
        return old


# --------------------------------------------------------------------------
# Loading the pack (GitHub, or a local copy for testing)
# --------------------------------------------------------------------------

def load_remote(args):
    if args.manifest:
        remote = LocalRemote(args.manifest, args.files_dir, args.installer_dir)
    else:
        remote = Remote.fetch()
    return remote, parse_pack(remote.read("pack.json"), remote)


def pack_summary(pack):
    count = sum(1 for c in pack["components"].values() if c["kind"] == "mod") + sum(
        1 for f in pack["repo_files"] if f["path"].startswith("mods/") and not f.get("component"))
    return f"Minecraft {pack['minecraft']}  -  Fabric  -  {count} mods" + (
        f"  -  pack v{pack['version']}" if pack["version"] else "")


def target_from_settings(settings):
    kind = settings.get("launcher", "minecraft")
    if kind not in dict(LAUNCHERS):
        kind = "minecraft"
    return kind, settings.get("folder"), settings.get("mc_dir"), settings.get("make_profile", True)


# --------------------------------------------------------------------------
# Text mode
# --------------------------------------------------------------------------

def cli_choose(pack, settings, args):
    """Optional mods / resource packs / shaders: saved choices, then flags, then (optionally) a menu."""
    sel = Selection(pack, settings.get("choices"))
    by_key = {c["id"]: c["id"] for c in sel.comps.values()}
    by_key.update({slugify(c["name"]): c["id"] for c in sel.comps.values()})

    def apply(key, value):
        cid = by_key.get(key) or by_key.get(slugify(key))
        if not cid:
            print(f'  ! no optional part called "{key}" (see --list-options)')
            return
        msg = sel.set(cid, value)
        if msg:
            print("  " + msg)

    for key in filter(None, (args.without or "").split(",")):
        apply(key.strip(), False)
    for key in filter(None, (args.with_ or "").split(",")):
        apply(key.strip(), True)
    if args.no_resourcepacks:
        apply(PACKS_ID, False)
    if args.no_shaders:
        apply(SHADERS_ID, False)
    if args.yes or args.without or args.with_ or args.no_resourcepacks or args.no_shaders:
        return sel

    rows = [PACKS_ID, SHADERS_ID] + [c["id"] for c in sel.optional_mods()]
    while True:
        print("\nWhat to install (type numbers to switch them on/off, or press Enter to continue):")
        for i, cid in enumerate(rows, 1):
            c = sel.comps[cid]
            lock = sel.locked_reason(cid)
            users = sel.used_by(cid)
            print(f"  {i:2}. [{'x' if sel.on[cid] else ' '}] {c['name']}"
                  + (f"  - {c['description']}" if c["description"] else "")
                  + (f"  ({lock})" if lock else (f"  (needed by {users})" if users else "")))
        answer = input("> ").strip()
        if not answer:
            return sel
        for tok in answer.replace(",", " ").split():
            if tok.isdigit() and 1 <= int(tok) <= len(rows):
                cid = rows[int(tok) - 1]
                msg = sel.set(cid, not sel.on[cid])
                if msg:
                    print("  " + msg)

def run_cli(args):
    print(f"\n  {APP_NAME} {INSTALLER_VERSION}\n  Checking GitHub for the latest pack...")
    try:
        remote, pack = load_remote(args)
    except InstallError as e:
        print(f"\nCouldn't load the pack: {e}")
        return 1

    update = None if args.no_self_update else self_update_info(pack, remote)
    if update:
        print(f"  A newer installer ({update[0]}) is available - updating...")
        try:
            me = apply_self_update(remote, update[1])
            relaunch(me, sys.argv[1:])
            return 0
        except (InstallError, OSError) as e:
            print(f"  Couldn't update the installer ({e}); continuing with this one.")

    if args.check:
        try:
            Installer(pack, Target("custom", folder=tempfile.gettempdir())).check()
            return 0
        except InstallError as e:
            print(f"\nProblem: {e}")
            return 1

    print(f"\n  {pack['name']}\n  {pack_summary(pack)}\n")
    settings = load_settings()
    kind, folder, mc_dir, make_profile = target_from_settings(settings)
    if args.launcher:
        kind, folder = args.launcher, args.path or (folder if args.launcher == kind else None)
    if args.mc_dir:
        mc_dir = args.mc_dir
    if args.no_profile:
        make_profile = False

    if not args.launcher and not args.yes:
        print("Which launcher?")
        for i, (k, label) in enumerate(LAUNCHERS, 1):
            print(f"  {i}. {label}" + ("   (last used)" if k == kind and settings else ""))
        answer = input(f"Number [{[k for k, _ in LAUNCHERS].index(kind) + 1}]: ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(LAUNCHERS):
            new_kind = LAUNCHERS[int(answer) - 1][0]
            if new_kind != kind:
                kind, folder = new_kind, None

    if kind != "minecraft" and not (args.path or folder):
        found = find_instances(kind)
        print("\n" + LAUNCHER_HINTS[kind])
        for i, (name, path) in enumerate(found, 1):
            print(f"  {i}. {name}   ({path})")
        answer = input("Number, or paste a folder path: " if found else "Paste the folder path: ").strip().strip('"')
        if answer.isdigit() and found and 1 <= int(answer) <= len(found):
            folder = str(found[int(answer) - 1][1])
        elif answer:
            folder = answer
        else:
            print("Cancelled.")
            return 1
    if args.path:
        folder = args.path

    target = Target(kind, folder, mc_dir, make_profile)
    selection = cli_choose(pack, settings, args)
    if not args.yes:
        where = target.mc_dir if kind == "minecraft" else target.folder
        if input(f"Install into {where}? [Y/n] ").strip().lower() not in ("", "y", "yes"):
            print("Cancelled.")
            return 1
    try:
        Installer(pack, target, selection=selection).run()
        save_settings({"launcher": kind, "folder": str(target.folder) if target.folder else None,
                       "mc_dir": str(target.mc_dir), "make_profile": make_profile,
                       "choices": selection.choices()})
        return 0
    except InstallError as e:
        print(f"\nInstall failed: {e}")
        return 1


# --------------------------------------------------------------------------
# Window
# --------------------------------------------------------------------------

def run_gui(args):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, scrolledtext

    root = tk.Tk()
    root.title(f"{APP_NAME} {INSTALLER_VERSION}")
    root.geometry("720x620")
    root.minsize(600, 500)

    state = {"pack": None, "remote": None, "instances": {}, "sel": None, "mod_vars": {},
             "popup": None, "popup_note": None}
    settings = load_settings()
    kind0, folder0, mc_dir0, profile0 = target_from_settings(settings)
    if args.launcher:
        kind0, folder0 = args.launcher, args.path
    if args.mc_dir:
        mc_dir0 = args.mc_dir

    frm = ttk.Frame(root, padding=16)
    frm.pack(fill="both", expand=True)
    title = ttk.Label(frm, text="Clark's Treehouse", font=("TkDefaultFont", 17, "bold"))
    title.pack(anchor="w")
    summary = ttk.Label(frm, text="Checking GitHub for the latest pack...")
    summary.pack(anchor="w", pady=(2, 12))

    grid = ttk.Frame(frm)
    grid.pack(fill="x")
    grid.columnconfigure(1, weight=1)

    ttk.Label(grid, text="Launcher:").grid(row=0, column=0, sticky="w", pady=3)
    labels = [label for _, label in LAUNCHERS]
    launcher_var = tk.StringVar(value=dict(LAUNCHERS)[kind0])
    launcher_box = ttk.Combobox(grid, textvariable=launcher_var, values=labels, state="readonly")
    launcher_box.grid(row=0, column=1, columnspan=2, sticky="we", padx=(6, 0), pady=3)

    where_label = ttk.Label(grid, text="")
    where_label.grid(row=1, column=0, sticky="w", pady=3)
    where_var = tk.StringVar()
    where_box = ttk.Combobox(grid, textvariable=where_var)
    where_box.grid(row=1, column=1, sticky="we", padx=6, pady=3)

    hint = ttk.Label(frm, text="", wraplength=660, foreground="#555")
    hint.pack(anchor="w", pady=(4, 0))
    profile_var = tk.BooleanVar(value=profile0 and not args.no_profile)
    profile_check = ttk.Checkbutton(frm, text="Add a profile to the Minecraft Launcher", variable=profile_var)
    profile_check.pack(anchor="w", pady=(6, 0))

    # ---- what to install --------------------------------------------------
    opts = ttk.Frame(frm)
    opts.pack(fill="x", pady=(10, 0))
    ttk.Label(opts, text="Install:").pack(side="left")
    packs_var = tk.BooleanVar(value=True)
    shaders_var = tk.BooleanVar(value=True)
    packs_check = ttk.Checkbutton(opts, text="Resource packs", variable=packs_var,
                                  command=lambda: toggle(PACKS_ID, packs_var.get()))
    shaders_check = ttk.Checkbutton(opts, text="Shaders", variable=shaders_var,
                                    command=lambda: toggle(SHADERS_ID, shaders_var.get()))
    mods_btn = ttk.Button(opts, text="Mods  \u25be", command=lambda: open_mods())
    packs_check.pack(side="left", padx=(8, 0))
    shaders_check.pack(side="left", padx=(12, 0))
    mods_btn.pack(side="left", padx=(12, 0))
    option_widgets = (packs_check, shaders_check, mods_btn)
    for w in option_widgets:
        w.state(["disabled"])
    note = ttk.Label(frm, text="", wraplength=660, foreground="#a15c00")
    note.pack(anchor="w", pady=(4, 0))

    def sync():
        sel = state["sel"]
        packs_var.set(sel.on[PACKS_ID])
        shaders_var.set(sel.on[SHADERS_ID])
        mods_btn.configure(text=sel.mods_label() + "  \u25be")
        for cid, var in state["mod_vars"].items():
            var.set(sel.on[cid])

    def toggle(cid, value):
        msg = state["sel"].set(cid, value)
        sync()
        note.configure(text=msg)
        if state["popup_note"] is not None:
            state["popup_note"].configure(text=msg)

    def close_mods():
        top = state["popup"]
        state.update(popup=None, popup_note=None, mod_vars={})
        if top is not None:
            top.destroy()

    def open_mods():
        if state["popup"] is not None:
            state["popup"].lift()
            return
        sel = state["sel"]
        top = tk.Toplevel(root)
        top.title("Choose mods")
        top.transient(root)
        top.geometry(f"560x480+{mods_btn.winfo_rootx()}+{mods_btn.winfo_rooty() + mods_btn.winfo_height()}")
        state["popup"] = top
        top.protocol("WM_DELETE_WINDOW", close_mods)

        outer = ttk.Frame(top, padding=10)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, wraplength=530, text="Untick anything you don't want. Grey ones are needed to play "
                  "on the server. If you untick something other mods need, those are unticked too.").pack(anchor="w")
        middle = ttk.Frame(outer)
        middle.pack(fill="both", expand=True, pady=(8, 6))
        canvas = tk.Canvas(middle, highlightthickness=0)
        scroll = ttk.Scrollbar(middle, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        top.bind("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))
        top.bind("<Button-4>", lambda e: canvas.yview_scroll(-1, "units"))
        top.bind("<Button-5>", lambda e: canvas.yview_scroll(1, "units"))

        groups = []
        for comp in sel.optional_mods():
            if comp["group"] not in groups:
                groups.append(comp["group"])
        for group in groups:
            ttk.Label(inner, text=group, font=("TkDefaultFont", 10, "bold")).pack(anchor="w", pady=(8, 2))
            for comp in sel.optional_mods():
                if comp["group"] != group:
                    continue
                cid = comp["id"]
                var = tk.BooleanVar(value=sel.on[cid])
                lock = sel.locked_reason(cid)
                text = comp["name"] + (f"  -  {comp['description']}" if comp["description"] else "")
                users = sel.used_by(cid)
                if lock:
                    text += f"   ({lock})"
                elif users:
                    text += f"   (needed by {users})"
                cb = ttk.Checkbutton(inner, text=text, variable=var,
                                     command=lambda c=cid, v=var: toggle(c, v.get()))
                if lock:
                    cb.state(["disabled"])
                cb.pack(anchor="w", padx=(10, 0))
                state["mod_vars"][cid] = var

        state["popup_note"] = ttk.Label(outer, text="", wraplength=530, foreground="#a15c00")
        state["popup_note"].pack(anchor="w")
        ttk.Button(outer, text="Done", command=close_mods).pack(anchor="e", pady=(6, 0))

    bar = ttk.Progressbar(frm, mode="indeterminate")
    bar.pack(fill="x", pady=(10, 8))
    log_box = scrolledtext.ScrolledText(frm, height=14, state="disabled", font=("TkFixedFont", 9))
    log_box.pack(fill="both", expand=True)
    buttons = ttk.Frame(frm)
    buttons.pack(fill="x", pady=(10, 0))
    btn = ttk.Button(buttons, text="Install", state="disabled")
    btn.pack(side="right")

    def kind_now():
        return next(k for k, label in LAUNCHERS if label == launcher_var.get())

    def browse():
        start = where_var.get()
        start = state["instances"].get(start, start)
        chosen = filedialog.askdirectory(initialdir=start if start and Path(start).is_dir() else str(Path.home()))
        if chosen:
            where_var.set(str(Path(chosen)))
    ttk.Button(grid, text="Browse...", command=browse).grid(row=1, column=2, pady=3)

    def refresh_where(initial_folder=None):
        kind = kind_now()
        hint.configure(text=LAUNCHER_HINTS[kind])
        if kind == "minecraft":
            profile_check.state(["!disabled"])
            where_label.configure(text="Minecraft folder:")
            where_box.configure(values=[])
            state["instances"] = {}
            where_var.set(initial_folder or mc_dir0 or str(default_minecraft_dir()))
            return
        profile_check.state(["disabled"])
        if kind == "custom":
            where_label.configure(text="Game folder:")
            state["instances"] = {}
            where_box.configure(values=[])
            where_var.set(initial_folder or "")
            return
        where_label.configure(text={"curseforge": "Profile:", "prism": "Instance:",
                                    "modrinth": "Instance:"}[kind])
        found = find_instances(kind)
        state["instances"] = {f"{name}   ({path})": str(path) for name, path in found}
        where_box.configure(values=list(state["instances"]))
        if initial_folder:
            match = next((lbl for lbl, p in state["instances"].items() if Path(p) == Path(initial_folder)), None)
            where_var.set(match or initial_folder)
            return
        pack_name = (state["pack"] or {}).get("name", "Clark's Treehouse").lower()
        best = next((lbl for lbl in state["instances"] if "treehouse" in lbl.lower() or pack_name in lbl.lower()), None)
        where_var.set(best or (next(iter(state["instances"]), "") if len(state["instances"]) == 1 else ""))
        if not found:
            write(f"No {dict(LAUNCHERS)[kind]} instances found in the usual place. "
                  "Create one first (see the hint above), or use Browse.")

    launcher_box.bind("<<ComboboxSelected>>", lambda e: refresh_where())

    events = queue.Queue()

    def write(msg):
        log_box.configure(state="normal")
        log_box.insert("end", msg + "\n")
        log_box.see("end")
        log_box.configure(state="disabled")

    def loader_worker():
        try:
            remote, pack = load_remote(args)
            events.put(("loaded", (remote, pack)))
        except InstallError as e:
            events.put(("load_error", str(e)))
        except Exception as e:
            events.put(("load_error", f"{type(e).__name__}: {e}"))

    def update_worker(remote, path):
        try:
            events.put(("updated", apply_self_update(remote, path, log=lambda m: events.put(("log", m)))))
        except (InstallError, OSError) as e:
            events.put(("update_failed", str(e)))

    def install_worker(target):
        try:
            Installer(state["pack"], target,
                      log=lambda m: events.put(("log", m)),
                      progress=lambda d, t: events.put(("progress", (d, t))),
                      selection=state["sel"]).run()
            events.put(("done", target))
        except InstallError as e:
            events.put(("error", str(e)))
        except Exception as e:
            events.put(("error", f"{type(e).__name__}: {e}"))

    def poll():
        try:
            while True:
                kind, payload = events.get_nowait()
                if kind == "log":
                    write(payload)
                elif kind == "loaded":
                    remote, pack = payload
                    state["remote"], state["pack"] = remote, pack
                    state["sel"] = Selection(pack, settings.get("choices"))
                    for w in option_widgets:
                        w.state(["!disabled"])
                    sync()
                    title.configure(text=pack["name"])
                    summary.configure(text=pack_summary(pack))
                    bar.stop()
                    bar.configure(mode="determinate", value=0)
                    update = None if args.no_self_update else self_update_info(pack, remote)
                    if update:
                        write(f"A newer installer ({update[0]}) is available. Updating it...")
                        bar.configure(mode="indeterminate")
                        bar.start(12)
                        threading.Thread(target=update_worker, args=(remote, update[1]), daemon=True).start()
                    else:
                        refresh_where(folder0)
                        btn.configure(state="normal", text="Install / Update")
                elif kind == "load_error":
                    bar.stop()
                    summary.configure(text="Couldn't load the pack.")
                    write(f"Couldn't load the pack: {payload}")
                    btn.configure(state="normal", text="Try again", command=retry_load)
                elif kind == "updated":
                    messagebox.showinfo("Installer updated",
                                        "The installer updated itself and will now restart.")
                    relaunch(payload, sys.argv[1:])
                    root.destroy()
                    return
                elif kind == "update_failed":
                    bar.stop()
                    write(f"Couldn't update the installer ({payload}). Continuing with this version.")
                    refresh_where(folder0)
                    btn.configure(state="normal", text="Install / Update")
                elif kind == "progress":
                    done, total = payload
                    if str(bar["mode"]) != "determinate":
                        bar.stop()
                        bar.configure(mode="determinate")
                    bar.configure(maximum=total, value=done)
                elif kind == "done":
                    target = payload
                    bar.stop()
                    bar.configure(mode="determinate", maximum=1, value=1)
                    save_settings({"launcher": target.kind,
                                   "folder": str(target.folder) if target.folder else None,
                                   "mc_dir": str(target.mc_dir), "make_profile": profile_var.get(),
                                   "choices": state["sel"].choices()})
                    btn.configure(text="Close", state="normal", command=root.destroy)
                    messagebox.showinfo("Installed", f"{state['pack']['name']} is installed and up to date!\n\n"
                                        + Installer(state["pack"], target).play_hint())
                elif kind == "error":
                    bar.stop()
                    write(f"\nInstall failed: {payload}")
                    btn.configure(text="Try again", state="normal", command=start)
                    for w in option_widgets:
                        w.state(["!disabled"])
                    messagebox.showerror("Install failed", payload)
        except queue.Empty:
            pass
        root.after(100, poll)

    def retry_load():
        btn.configure(state="disabled")
        summary.configure(text="Checking GitHub for the latest pack...")
        bar.configure(mode="indeterminate")
        bar.start(12)
        threading.Thread(target=loader_worker, daemon=True).start()

    def start():
        kind = kind_now()
        where = where_var.get().strip().strip('"')
        where = state["instances"].get(where, where)
        if kind != "minecraft" and not where:
            messagebox.showwarning("Pick a folder", "Pick the profile / instance to install into first.")
            return
        if kind == "minecraft":
            target = Target(kind, mc_dir=where or None, make_profile=profile_var.get())
        else:
            target = Target(kind, folder=where, mc_dir=mc_dir0)
        btn.configure(state="disabled")
        close_mods()
        for w in option_widgets:
            w.state(["disabled"])
        log_box.configure(state="normal")
        log_box.delete("1.0", "end")
        log_box.configure(state="disabled")
        bar.configure(mode="indeterminate", value=0)
        bar.start(12)
        threading.Thread(target=install_worker, args=(target,), daemon=True).start()

    btn.configure(command=start)
    refresh_where(folder0)
    bar.start(12)
    threading.Thread(target=loader_worker, daemon=True).start()
    root.after(100, poll)
    root.mainloop()
    return 0


def main():
    ap = argparse.ArgumentParser(description=f"{APP_NAME} {INSTALLER_VERSION}")
    ap.add_argument("--launcher", choices=[k for k, _ in LAUNCHERS], help="which launcher to install for")
    ap.add_argument("--path", help="CurseForge profile / instance / game folder to install into")
    ap.add_argument("--mc-dir", help="Minecraft folder (default: the launcher's .minecraft)")
    ap.add_argument("--no-profile", action="store_true", help="don't add a Minecraft Launcher profile")
    ap.add_argument("--nogui", action="store_true", help="text mode")
    ap.add_argument("--check", action="store_true", help="look everything up and report problems, install nothing")
    ap.add_argument("-y", "--yes", action="store_true", help="don't ask questions (text mode)")
    ap.add_argument("--no-self-update", action="store_true", help="don't update the installer itself")
    ap.add_argument("--without", help="optional mods to leave out, comma-separated (e.g. zoomify,capes)")
    ap.add_argument("--with", dest="with_", help="optional mods to put back, comma-separated")
    ap.add_argument("--no-resourcepacks", action="store_true", help="don't install the resource packs")
    ap.add_argument("--no-shaders", action="store_true", help="don't install the shaders")
    ap.add_argument("--manifest", help="test with a local pack.json instead of GitHub")
    ap.add_argument("--files-dir", help="with --manifest: local copy of the files/ folder")
    ap.add_argument("--installer-dir", help="with --manifest: local copy of the installer/ folder")
    ap.add_argument("--updated", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.updated:
        cleanup_old_installer()

    headless = platform.system() == "Linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if not (args.nogui or args.check or headless):
        try:
            return run_gui(args)
        except ImportError:
            print("(tkinter isn't available - using text mode)")
        except Exception as e:  # e.g. TclError: no display
            if type(e).__name__ != "TclError":
                raise
            print("(couldn't open a window - using text mode)")
    return run_cli(args)


if __name__ == "__main__":
    sys.exit(main())
