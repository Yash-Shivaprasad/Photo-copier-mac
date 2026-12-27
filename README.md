# Photo Copier for Mac

Insert a CD, DVD, memory card or USB drive. Every file on it is copied to `<save folder>/<disk name>/`, and the disk is ejected with a notification when everything is saved.

## Start it

Double-click **Start Photo Copier.command**, or run:

```bash
python3 photo_copier_mac.py
```

It needs Python 3.8 or newer with Tk 8.6. There is nothing to `pip install`. If macOS blocks the file the first time, right-click it and choose Open.

## What it does

- **Picks up where it left off.** Files that are already saved are skipped, so a half-copied disk can be put back in.
- **Keeps both files** when two different files have the same name. The second becomes `photo (1).jpg`.
- **Keeps the disk in if anything fails.** Click Retry, or Eject to give up on those files.
- **Ignores app installers** and other mounted disk images (`.dmg`), and the drive that holds your save folder.
- **Ejects blank discs**, but only when no disc is mounted or being copied and the drive has kept reporting "blank" for 30 seconds.
- **Leaves out hidden files**, such as `.DS_Store` and `.Trashes`.

## Use your own icon

Replace `icon.png` with any picture of the same name, then reopen the app. Square pictures look best. It appears in the window and the Dock. macOS does not let a script change the icon on its notifications.

## Files it keeps

- Save folder setting: `~/Library/Application Support/PhotoCopier/config.json`
- Log: `~/Library/Logs/PhotoCopier/copier.log`

## Tests

```bash
python3 -m unittest discover tests
```

## License

[MIT](LICENSE)
