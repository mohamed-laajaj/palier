//! Hardened private temporary upload directories, 0600 temp files, and random IDs.

use std::io::{self, Write};
use std::path::{Path, PathBuf};

#[cfg(any(
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "openbsd",
    target_os = "netbsd",
    target_os = "dragonfly",
))]
const O_NOFOLLOW: i32 = 0x0100;
#[cfg(all(target_os = "linux", any(target_arch = "aarch64", target_arch = "arm")))]
const O_NOFOLLOW: i32 = 0x10000;
#[cfg(all(
    target_os = "linux",
    not(any(target_arch = "aarch64", target_arch = "arm"))
))]
const O_NOFOLLOW: i32 = 0x20000;


/// Create a private, non-predictable `0700` upload directory using a 128-bit cryptographic nonce.
/// Never uses `create_dir_all` and atomically rejects pre-existing directories or symlinks.
pub(super) fn create_secure_upload_dir() -> io::Result<PathBuf> {
    let base = std::env::var_os("_PALIER_UPLOAD_ROOT")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    let pid = std::process::id();
    for _ in 0..8 {
        let nonce = new_id()?;
        let dir = base.join(format!("palier-uploads-{pid}-{nonce}"));
        let mut builder = std::fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        match builder.create(&dir) {
            Ok(()) => {
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    let meta = std::fs::symlink_metadata(&dir)?;
                    if !meta.file_type().is_dir() || meta.file_type().is_symlink() {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidInput,
                            "upload_dir is not a real directory",
                        ));
                    }
                    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))?;
                }
                return Ok(dir);
            }
            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "failed to create unique upload directory",
    ))
}

/// Open a new spooled upload temp file with hardened permissions (`0600`, `create_new`, `O_NOFOLLOW`)
/// and post-open `fstat` verification (`is_file`, `nlink == 1`, `uid == dir.uid`, `fchmod 0600`).
pub(crate) fn open_secure_temp_file(dir: &Path, path: &Path) -> io::Result<std::fs::File> {
    #[cfg(unix)]
    let dir_uid = {
        use std::os::unix::fs::MetadataExt;
        let dir_meta = std::fs::symlink_metadata(dir)?;
        if !dir_meta.file_type().is_dir() || dir_meta.file_type().is_symlink() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "upload directory is missing or a symlink",
            ));
        }
        dir_meta.uid()
    };
    #[cfg(not(unix))]
    let _ = dir;

    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
        opts.custom_flags(O_NOFOLLOW);
    }
    let file = opts.open(path)?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let meta = file.metadata()?;
        if !meta.is_file() || meta.nlink() != 1 || meta.uid() != dir_uid {
            drop(file);
            let _ = std::fs::remove_file(path);
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "spooled file failed ownership/link verification",
            ));
        }
        file.set_permissions(std::fs::Permissions::from_mode(0o600))?;
    }
    Ok(file)
}

/// Atomically spool a large upload to a `0600` temp file under `dir`.
pub(super) fn spool_upload_atomic(dir: &Path, id: &str, data: &[u8]) -> io::Result<PathBuf> {
    let tmp_path = dir.join(format!("{id}.tmp"));
    let final_path = dir.join(format!("{id}.upload"));
    let write_res = (|| -> io::Result<()> {
        let mut file = open_secure_temp_file(dir, &tmp_path)?;
        file.write_all(data)?;
        file.flush()?;
        Ok(())
    })();
    if let Err(err) = write_res {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(err);
    }
    if let Err(err) = std::fs::rename(&tmp_path, &final_path) {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(err);
    }
    Ok(final_path)
}

/// The id is what lets a browser resume a session, so it must not be guessable.
pub(crate) fn new_id() -> io::Result<String> {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).map_err(io::Error::other)?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

