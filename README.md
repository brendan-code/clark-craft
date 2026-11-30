# Clark's Treehouse modpack

The modpack for the **Clark's Treehouse** Minecraft server (Minecraft 26.3, Fabric).

## Players: how to install

1. Download the installer:
   **[ClarkCraft.exe](https://github.com/brendan-code/clarks-treehouse-pack/raw/main/installer/ClarkCraft.exe)**
   *(Have Python instead? [installer.py](https://github.com/brendan-code/clarks-treehouse-pack/raw/main/installer/installer.py) works on Windows, Mac and Linux.)*
2. Run it, pick your launcher, click **Install / Update**.
   Don't want everything? Untick **Resource packs** or **Shaders**, or open **Mods** and untick the ones you
   don't want. Mods that other mods need are handled for you, and the grey ones are needed for the server.
   - **Minecraft Launcher:** nothing to set up. Play vanilla Minecraft once first if you never have.
   - **CurseForge:** first make a profile: *Create Custom Profile > Minecraft 26.3 > Fabric*, name it *Clark's Treehouse*. Then pick it in the installer.
   - **Prism / MultiMC** or **Modrinth App:** first make a Minecraft 26.3 Fabric instance, then pick it in the installer.
3. Play. The server is already in your Multiplayer list.

**When the pack updates, just run the installer again.** It remembers your launcher, adds new mods, updates
changed ones, removes old ones, and updates itself. Mods you added yourself are left alone.

If Windows SmartScreen warns about the installer: *More info > Run anyway*. It isn't signed, that's all.

## What's in this repository

| Path | What it is |
|---|---|
| `pack.json` | Minecraft version, the server, and the mods downloaded from Modrinth |
| `files/mods/` | Our own mods (not on Modrinth). Installed for everyone |
| `files/resourcepacks/`, `files/shaderpacks/` | Packs that aren't on Modrinth |
| `files/config/` | Default settings, written only if a player doesn't have that file yet |
| `installer/` | The installer itself |
