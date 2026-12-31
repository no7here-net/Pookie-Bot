// Pookie Bot - Discord bot for GYATatouille
// Copyright (C) 2026 no7here
//
// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU Affero General Public License as published
// by the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
// GNU Affero General Public License for more details.

// You should have received a copy of the GNU Affero General Public License
// along with this program.  If not, see <https://www.gnu.org/licenses/>.

// ========================================================================

// Handles opening images, kept away from the rest of the bot as they can be sent by anyone
// - Loads the models for reading text, if it's given the path to both of them
// - Locks itself down so it can't open files, use the network or start other programs
// - Reads images from stdin, each one being "l" to look at it, "t" to read its text or "s" to shrink it, then 4 bytes for its size & the file itself
// - Replies to each one with a line of JSON

use std::error::Error;
use std::io::{Cursor, Read, Write, stdin, stdout};

use image::imageops::FilterType;
use image::codecs::jpeg::JpegEncoder;
use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader, RgbImage};
use image_hasher::{HashAlg, HasherConfig};
use ocrs::{ImageSource, OcrEngine, OcrEngineParams};
use rten::Model;
use seccompiler::{BpfProgram, SeccompAction, SeccompFilter};
use serde_json::{Value, json};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

const MAX_FILE_SIZE: usize = 20 * 1024 * 1024;
const MAX_PIXELS: u64 = 70_000_000;
const MAX_MEMORY: u64 = 2 * 1024 * 1024 * 1024;

// Text is still readable at this size, and anything larger only takes longer
const MAX_TEXT_DIMENSION: u32 = 2000;
const JPEG_QUALITY: u8 = 80;
const MAX_TEXT_LENGTH: usize = 20_000;

// Everything the scanner is allowed to ask the system for, anything else is refused
const ALLOWED: [i64; 19] = [
    libc::SYS_read, libc::SYS_readv, libc::SYS_write, libc::SYS_writev,
    libc::SYS_mmap, libc::SYS_munmap, libc::SYS_mremap, libc::SYS_mprotect, libc::SYS_madvise, libc::SYS_brk,
    libc::SYS_futex, libc::SYS_sched_yield, libc::SYS_getrandom, libc::SYS_clock_gettime, libc::SYS_sigaltstack, libc::SYS_rt_sigreturn, libc::SYS_rt_sigaction,
    libc::SYS_exit, libc::SYS_exit_group,
];

fn main() -> Result<()> {
    let models: Vec<String> = std::env::args().skip(1).collect();
    let reader = match models.as_slice() {
        [detection, recognition] => Some(load_reader(detection, recognition)?),
        _ => None,
    };

    lock_down()?;
    reply(json!({"ready": true}))?;

    let mut request = [0; 5];

    // Stops by itself once the bot does, as there is nothing left to read from
    while stdin().read_exact(&mut request).is_ok() {
        let [action, size @ ..] = request;
        let size = u32::from_be_bytes(size) as usize;

        if size > MAX_FILE_SIZE {
            return Err("The file is too large.".into());
        }

        let mut file = vec![0; size];
        stdin().read_exact(&mut file)?;

        let result = match action {
            b't' => read(&file, reader.as_ref()),
            b's' => shrink(&file),
            _ => look(&file),
        };
        reply(result.unwrap_or_else(|error| json!({"error": error.to_string()})))?;
    }

    Ok(())
}

// Limits memory & what the system will do for the scanner, which can't be undone
fn lock_down() -> Result<()> {
    let limit = libc::rlimit { rlim_cur: MAX_MEMORY, rlim_max: MAX_MEMORY };

    if unsafe { libc::setrlimit(libc::RLIMIT_AS, &limit) } != 0 {
        return Err("Failed to limit memory.".into());
    }

    let rules = ALLOWED.iter().map(|&call| (call, vec![])).collect();
    let filter = SeccompFilter::new(rules, SeccompAction::Errno(libc::EPERM as u32), SeccompAction::Allow, std::env::consts::ARCH.try_into()?)?;
    let program: BpfProgram = filter.try_into()?;
    seccompiler::apply_filter_all_threads(&program)?;

    Ok(())
}

fn reply(value: Value) -> Result<()> {
    writeln!(stdout(), "{value}")?;
    stdout().flush()?;

    Ok(())
}

// Works out what an image looks like
fn look(file: &[u8]) -> Result<Value> {
    let image = open(file)?;

    Ok(json!({
        "phash": hash(&image, HashAlg::Median, true),
        "dhash": hash(&image, HashAlg::Gradient, false)
    }))
}

// Reads the text in an image
fn read(file: &[u8], reader: Option<&OcrEngine>) -> Result<Value> {
    let reader = reader.ok_or("There are no models for reading text.")?;
    let image = resize(open(file)?);
    let input = reader.prepare_input(ImageSource::from_bytes(image.as_raw(), image.dimensions())?)?;
    let text: String = reader.get_text(&input)?.chars().take(MAX_TEXT_LENGTH).collect();

    Ok(json!({"text": text}))
}

// Turns an image into a smaller JPEG, or the first frame if it's animated
fn shrink(file: &[u8]) -> Result<Value> {
    let image = resize(open(file)?);
    let mut jpeg = Vec::new();
    JpegEncoder::new_with_quality(&mut jpeg, JPEG_QUALITY).encode_image(&image)?;

    Ok(json!({"jpeg": to_hex(&jpeg)}))
}

fn resize(image: RgbImage) -> RgbImage {
    if image.width().max(image.height()) <= MAX_TEXT_DIMENSION {
        return image;
    }

    DynamicImage::from(image).resize(MAX_TEXT_DIMENSION, MAX_TEXT_DIMENSION, FilterType::Triangle).into_rgb8()
}

fn load_reader(detection: &str, recognition: &str) -> Result<OcrEngine> {
    let engine = OcrEngine::new(OcrEngineParams {
        detection_model: Some(Model::load_file(detection)?),
        recognition_model: Some(Model::load_file(recognition)?),
        ..Default::default()
    })?;

    // Start every thread it uses now, as that isn't allowed after locking down
    rayon::broadcast(|_| ());
    rten::thread_pool().run(|| rayon::broadcast(|_| ()));

    Ok(engine)
}

// Opens an image based on what's in it rather than what it says it is
fn open(file: &[u8]) -> Result<RgbImage> {
    let format = image::guess_format(file)?;

    if !matches!(format, ImageFormat::Gif | ImageFormat::Jpeg | ImageFormat::Png | ImageFormat::WebP) {
        return Err("The file isn't a supported type of image.".into());
    }

    // Check the dimensions first, as a tiny file can take up a huge amount of memory once it's opened
    let (width, height) = ImageReader::with_format(Cursor::new(file), format).into_dimensions()?;

    if u64::from(width) * u64::from(height) > MAX_PIXELS {
        return Err("The image has too many pixels.".into());
    }

    // Phones save photos sideways with a note of which way up they go
    let mut decoder = ImageReader::with_format(Cursor::new(file), format).into_decoder()?;
    let orientation = decoder.orientation()?;
    let mut image = DynamicImage::from_decoder(decoder)?;
    image.apply_orientation(orientation);

    Ok(image.into_rgb8())
}

// Turns what an image looks like into 64 bits, which stay nearly the same if it's resized or saved again
fn hash(image: &RgbImage, algorithm: HashAlg, simplify: bool) -> String {
    let config = HasherConfig::new().hash_size(8, 8).hash_alg(algorithm);
    let config = if simplify { config.preproc_dct() } else { config };

    to_hex(config.to_hasher().hash_image(image).as_bytes())
}

fn to_hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}
