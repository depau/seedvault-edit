# seedvault-edit

Edit the data of a single app inside a [Seedvault](https://github.com/seedvault-app/seedvault)
backup, then restore only that app. This changes an app's private files without root.

The edited data goes into a new, labelled snapshot that contains nothing but that app. The tool
never writes to the backup folder: it puts the new files in a separate directory for you to copy.

Supports the current backup format (version 2). Needs Python 3.14 and
[uv](https://docs.astral.sh/uv/).

> [!WARNING]
> The recovery code decrypts all of your backups. Only enter it on a computer you trust. The tool
> asks for it without showing it, and neither stores it nor uses the network.

## Usage

The app must have data in the backup. Android skips apps that were force-stopped, so open the app
once before you run the backup.

1. Run a backup in Seedvault. When it is done, copy the `.SeedVaultAndroidBackup` folder from the
   backup location to the computer. Keep this copy until everything works.

2. Unpack the app's data:

   ```sh
   uv run seedvault-edit list backup/
   uv run seedvault-edit extract backup/ org.example.app work/
   ```

3. Edit it. For most apps, `work/files/apps/<package>/` has one directory per storage area. Files
   can be changed, added and removed, except for `_manifest`.

   | Directory | On the device |
   | --- | --- |
   | `f` | `files/` |
   | `sp` | `shared_prefs/` |
   | `db` | `databases/` |
   | `r` | other files in the data directory |
   | `d_f`, `d_sp`, `d_db`, `d_r` | the same in device-protected storage |
   | `ef` | `files/` in external storage |

   Apps with a key-value backup have `work/data.db` instead, an SQLite database with the table
   `kv_entry(key, value)`. The format of the values is up to the app.

4. Create the snapshot, and copy the new files into the backup location:

   ```sh
   uv run seedvault-edit create backup/ work/ new/ --label "EDITED Example: enable feature"
   ```

   `new/` has the layout of `.SeedVaultAndroidBackup`. No file in it exists there already. For
   WebDAV, with a remote set up in [rclone](https://rclone.org/webdav/):

   ```sh
   rclone copy --immutable new/ remote:.SeedVaultAndroidBackup
   ```

5. Check that the snapshot is listed, then run the restore command that `create` printed:

   ```sh
   adb shell bmgr list sets
   adb shell bmgr restore <token> org.example.app
   ```

   This replaces all data of the app. Don't skip the first command: if Seedvault can't find the
   snapshot, it silently restores the app from another one. Both can take minutes with WebDAV.

   Check the result in the app. `restoreFinished: 0` also appears when there was nothing to restore.

6. Remove the snapshot before the next backup. Copy the backup folder again, and delete the files
   that this lists from the backup location:

   ```sh
   uv run seedvault-edit removable backup/ <token>
   ```

   Always use a fresh copy here: a later backup may have started to use the same files, which are
   then not listed. With rclone, save the list to a file and run:

   ```sh
   rclone delete --files-from list.txt remote:.SeedVaultAndroidBackup
   ```

## Example: body temperature in Pixel Thermometer

Without Google Play services, for example on CalyxOS with microG, the Thermometer app of the Pixel
Pro phones only offers body temperature with a US SIM. The list of other supported countries is a
flag that Google's servers send, and it never arrives. Once enabled, the feature stays on: the app
remembers it in `shared_prefs/thermometer.xml` and then skips the country check.

So follow the steps above for the package `com.google.android.apps.pixel.health`. In step 3, create
`work/files/apps/com.google.android.apps.pixel.health/sp/thermometer.xml`, or add the `<boolean>`
line if the file exists:

```xml
<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<map>
    <boolean name="is_bts_activated" value="true" />
</map>
```

After the restore, open the app: it now offers body temperature. This lasts until you clear the
app's data or uninstall it. Later backups include it.

This was done on a Pixel 9 Pro with CalyxOS (Android 17) and version 1.0.947990598 of the app.
Google offers the feature [only in some countries](https://support.google.com/googlehealth/answer/14505224),
so check that yours is one of them.

## Effect on normal backups

An edited snapshot is dated just before the oldest normal one, on the same day. So Seedvault never
bases a backup on it, and it does not take the place of a normal snapshot when old ones are
removed. If you forget to remove it, Seedvault does so itself once there are three newer ones.

## Limitations

- The snapshot does not contain the app itself, so the app must be installed.
- Restore with `bmgr`. Restoring an edited snapshot in Seedvault's own interface is not tested.
- The app must allow backups. Files it excludes from backups can be added, but Android ignores
  them.

## Development

```sh
uv run pytest
protoc -I src/seedvault_edit --python_out=src/seedvault_edit snapshot.proto
```

`snapshot.proto` comes from Seedvault.
