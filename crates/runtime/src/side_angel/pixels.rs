//! Local measurement for a bounded, non-interlaced 8-bit PNG. No text chunks,
//! filenames or supplied labels participate in the derived observation.
use super::*;
use std::os::raw::{c_int, c_ulong};

#[link(name = "z")]
unsafe extern "C" {
    fn uncompress(out: *mut u8, length: *mut c_ulong, input: *const u8, bytes: c_ulong) -> c_int;
    fn crc32(initial: c_ulong, data: *const u8, length: libc::c_uint) -> c_ulong;
}

fn number(bytes: &[u8]) -> Result<u32> {
    Ok(u32::from_be_bytes(bytes.try_into().context("invalid_png")?))
}

fn predictor(filter: u8, left: u8, above: u8, diagonal: u8) -> Result<u8> {
    match filter {
        0 => Ok(0),
        1 => Ok(left),
        2 => Ok(above),
        3 => Ok(((u16::from(left) + u16::from(above)) / 2) as u8),
        4 => {
            let p = i32::from(left) + i32::from(above) - i32::from(diagonal);
            let a = (p - i32::from(left)).abs();
            let b = (p - i32::from(above)).abs();
            let c = (p - i32::from(diagonal)).abs();
            Ok(if a <= b && a <= c {
                left
            } else if b <= c {
                above
            } else {
                diagonal
            })
        }
        _ => anyhow::bail!("invalid_png"),
    }
}

pub(super) fn describe(bytes: &[u8]) -> Result<Value> {
    ensure!(
        bytes.starts_with(b"\x89PNG\r\n\x1a\n") && bytes.len() <= 2_097_152,
        "invalid_png"
    );
    let mut rest = &bytes[8..];
    let mut header = None;
    let mut data = Vec::new();
    let mut chunks = 0;
    loop {
        chunks += 1;
        ensure!(rest.len() >= 12 && chunks <= 512, "invalid_png");
        let n = number(&rest[..4])? as usize;
        ensure!(n <= rest.len() - 12, "invalid_png");
        let kind = &rest[4..8];
        let payload = &rest[8..8 + n];
        // SAFETY: length includes just the type and payload in the checked slice.
        let actual = unsafe { crc32(0, rest[4..8 + n].as_ptr(), (n + 4) as libc::c_uint) };
        ensure!(
            actual == c_ulong::from(number(&rest[8 + n..12 + n])?),
            "invalid_png_crc"
        );
        rest = &rest[n + 12..];
        match kind {
            b"IHDR" => {
                ensure!(
                    chunks == 1 && n == 13 && payload[8] == 8 && payload[10..] == [0, 0, 0],
                    "unsupported_png"
                );
                let width = number(&payload[..4])? as usize;
                let height = number(&payload[4..8])? as usize;
                ensure!(
                    (1..=2048).contains(&width)
                        && (1..=2048).contains(&height)
                        && width * height <= 1_048_576,
                    "image_too_large"
                );
                let stride: usize = match payload[9] {
                    0 => 1,
                    2 => 3,
                    4 => 2,
                    6 => 4,
                    _ => anyhow::bail!("unsupported_png"),
                };
                header = Some((width, height, stride));
            }
            b"IDAT" if header.is_some() => data.extend_from_slice(payload),
            b"IEND" if n == 0 && rest.is_empty() => break,
            b"acTL" | b"tRNS" => anyhow::bail!("unsupported_png"),
            b"PLTE" => (),
            _ if kind[0].is_ascii_lowercase() => (),
            _ => anyhow::bail!("invalid_png"),
        }
    }
    let (width, height, stride) = header.context("invalid_png")?;
    ensure!(!data.is_empty(), "invalid_png");
    let row = width * stride + 1;
    let mut pixels = vec![0_u8; row * height];
    let mut size = pixels.len() as c_ulong;
    // SAFETY: both slices remain allocated, are disjoint and match the given
    // lengths. zlib receives exactly one output buffer and cannot grow it.
    let result = unsafe {
        uncompress(
            pixels.as_mut_ptr(),
            &mut size,
            data.as_ptr(),
            data.len() as c_ulong,
        )
    };
    ensure!(
        result == 0 && size as usize == pixels.len(),
        "invalid_png_data"
    );
    // Four by four regions, averaged on a white matte and ordered top to bottom.
    let columns = width.min(4);
    let rows = height.min(4);
    let mut cells = vec![[0_u64; 4]; columns * rows];
    for y in 0..height {
        let offset = y * row;
        let filter = pixels[offset];
        for x in 0..row - 1 {
            let i = offset + x + 1;
            let left = if x >= stride { pixels[i - stride] } else { 0 };
            let above = if y > 0 { pixels[i - row] } else { 0 };
            let diagonal = if y > 0 && x >= stride {
                pixels[i - row - stride]
            } else {
                0
            };
            pixels[i] = pixels[i].wrapping_add(predictor(filter, left, above, diagonal)?);
        }
        for x in 0..width {
            let start = offset + x * stride + 1;
            let color = &pixels[start..start + stride];
            let alpha = if stride == 2 || stride == 4 {
                u64::from(color[stride - 1])
            } else {
                255
            };
            let cell = &mut cells[(y * rows / height) * columns + x * columns / width];
            for channel in 0..3 {
                let component = if stride <= 2 {
                    color[0]
                } else {
                    color[channel]
                };
                cell[channel] += u64::from(component) * alpha + 255 * (255 - alpha);
            }
            cell[3] += 255;
        }
    }
    let rgb: Vec<[u64; 3]> = cells
        .into_iter()
        .map(|c| [c[0] / c[3], c[1] / c[3], c[2] / c[3]])
        .collect();
    Ok(
        json!({"method":"local_png_rgb_means_v1","width":width,"height":height,"matte":"white",
        "order":"row major from top left","rows":rows,"columns":columns,"rgb":rgb}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reads_pixels_and_rejects_damage() -> Result<()> {
        let mut bytes = vec![
            137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82, 0, 0, 0, 2, 0, 0, 0, 1,
            8, 2, 0, 0, 0, 123, 64, 232, 221, 0, 0, 0, 13, 73, 68, 65, 84, 120, 156, 99, 248, 207,
            0, 4, 255, 1, 7, 0, 1, 255, 226, 35, 158, 89, 0, 0, 0, 0, 73, 69, 78, 68, 174, 66, 96,
            130,
        ];
        assert_eq!(describe(&bytes)?["rgb"], json!([[255, 0, 0], [0, 0, 255]]));
        bytes[45] ^= 1;
        assert!(describe(&bytes).is_err());
        Ok(())
    }
}
