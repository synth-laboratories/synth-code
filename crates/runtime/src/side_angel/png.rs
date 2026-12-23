//! The size of a complete PNG. Every chunk is checked, so a damaged file is refused here and not
//! by the provider in the middle of a turn.
use super::*;
use std::os::raw::c_ulong;

pub(super) const SIGNATURE: &[u8] = b"\x89PNG\r\n\x1a\n";
const CHUNKS_MAX: usize = 4096;
const SIDE_MAX: u32 = 8192;

#[link(name = "z")]
unsafe extern "C" {
    fn crc32(initial: c_ulong, data: *const u8, length: libc::c_uint) -> c_ulong;
}

fn number(bytes: &[u8]) -> Result<u32> {
    Ok(u32::from_be_bytes(bytes.try_into().context("invalid_png")?))
}

/// Width and height in pixels.
pub(super) fn size(bytes: &[u8]) -> Result<(u32, u32)> {
    let mut rest = bytes.strip_prefix(SIGNATURE).context("invalid_png")?;
    let mut size = None;
    let mut data = false;
    for index in 0..CHUNKS_MAX {
        ensure!(rest.len() >= 12, "invalid_png");
        let length = number(&rest[..4])? as usize;
        ensure!(length <= rest.len() - 12, "invalid_png");
        let checked = &rest[4..8 + length];
        // SAFETY: the pointer and length describe the one checked slice above.
        let actual = unsafe { crc32(0, checked.as_ptr(), checked.len() as libc::c_uint) };
        ensure!(
            actual == c_ulong::from(number(&rest[8 + length..12 + length])?),
            "invalid_png_crc"
        );
        let (kind, payload) = checked.split_at(4);
        rest = &rest[12 + length..];
        match kind {
            b"IHDR" => {
                ensure!(index == 0 && length == 13, "invalid_png");
                let (width, height) = (number(&payload[..4])?, number(&payload[4..8])?);
                ensure!(width > 0 && height > 0, "invalid_png");
                ensure!(width <= SIDE_MAX && height <= SIDE_MAX, "image_too_large");
                size = Some((width, height));
            }
            b"IDAT" => data = true,
            b"IEND" => {
                ensure!(data && rest.is_empty(), "invalid_png");
                return size.context("invalid_png");
            }
            _ => {}
        }
    }
    anyhow::bail!("invalid_png")
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reads_size_and_rejects_damage() -> Result<()> {
        let mut bytes = vec![
            137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82, 0, 0, 0, 2, 0, 0, 0, 1,
            8, 2, 0, 0, 0, 123, 64, 232, 221, 0, 0, 0, 13, 73, 68, 65, 84, 120, 156, 99, 248, 207,
            0, 4, 255, 1, 7, 0, 1, 255, 226, 35, 158, 89, 0, 0, 0, 0, 73, 69, 78, 68, 174, 66, 96,
            130,
        ];
        assert_eq!(size(&bytes)?, (2, 1));
        assert!(size(&bytes[..bytes.len() - 12]).is_err());
        bytes[45] ^= 1;
        assert!(size(&bytes).is_err());
        Ok(())
    }
}
