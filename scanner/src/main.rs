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
// - Shrinking also has 4 bytes before the file for how small it has to be
// - Replies to each one with a line of JSON

use std::borrow::Cow;
use std::error::Error;
use std::io::{Cursor, Read, Write, stdin, stdout};
use std::time::{Duration, Instant};

use image::codecs::jpeg::JpegEncoder;
use image::imageops::{self, FilterType};
use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader, Pixel, Rgb, RgbImage, RgbaImage};
use image_hasher::{HashAlg, HasherConfig};
use ocrs::{ImageSource, OcrEngine, OcrEngineParams};
use rten::Model;
use seccompiler::{BpfProgram, SeccompAction, SeccompFilter};
use serde_json::{Value, json};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

const MAX_FILE_SIZE: usize = 50 * 1024 * 1024;
const MAX_PIXELS: u64 = 70_000_000;
const MAX_MEMORY: u64 = 2 * 1024 * 1024 * 1024;

// Text is still sharp at this quality
const JPEG_QUALITY: u8 = 90;

// Everything is read at this size first, as anything larger only takes longer
const MAX_TEXT_DIMENSION: f64 = 2000.0;
const MAX_TEXT_LENGTH: usize = 20_000;

// Small text gets lost in anything larger than this, as the model makes every image the same size
const MAX_WHOLE_WIDTH: u32 = 1600;
const MAX_WHOLE_HEIGHT: u32 = 3500;

// Those are read again in pieces of this size, such as 8 of them for a 4K screenshot
const PIECE_WIDTH: u32 = 1200;
const PIECE_HEIGHT: u32 = 1600;
const MAX_PIECES_PIXELS: f64 = 8_500_000.0;
const MAX_PIECES_TIME: Duration = Duration::from_secs(20);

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

        // Shrinking has an extra 4 bytes
        if size > MAX_FILE_SIZE + 4 {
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
    let (image, _) = open(file)?;

    Ok(json!({
        "phash": hash(&image, HashAlg::Median, true),
        "dhash": hash(&image, HashAlg::Gradient, false)
    }))
}

// Reads the text in an image
fn read(file: &[u8], reader: Option<&OcrEngine>) -> Result<Value> {
    let reader = reader.ok_or("There are no models for reading text.")?;
    let started_at = Instant::now();
    let (image, other) = open(file)?;
    let mut text = read_image(&image, reader, started_at)?;

    // Any text that's the same colour as the first background can only be seen on the other one
    if let Some(other) = other {
        text.push('\n');
        text.push_str(&read_image(&other, reader, started_at)?);
    }

    let text: String = text.chars().take(MAX_TEXT_LENGTH).collect();

    Ok(json!({"text": text}))
}

fn read_image(image: &RgbImage, reader: &OcrEngine, started_at: Instant) -> Result<String> {
    let (width, height) = image.dimensions();
    let mut text = read_piece(&resize(image, MAX_TEXT_DIMENSION / f64::from(width.max(height))), reader)?;

    // Go over it again in pieces if any small text could have been missed
    if width > MAX_WHOLE_WIDTH || height > MAX_WHOLE_HEIGHT {
        let image = resize(image, (MAX_PIECES_PIXELS / (f64::from(width) * f64::from(height))).sqrt());

        for y in split(image.height(), PIECE_HEIGHT) {
            for x in split(image.width(), PIECE_WIDTH) {
                // Stop if there's enough already or it's taking too long, as other images could be waiting
                if text.len() > MAX_TEXT_LENGTH || started_at.elapsed() > MAX_PIECES_TIME {
                    break;
                }

                let piece = imageops::crop_imm(&*image, x, y, PIECE_WIDTH, PIECE_HEIGHT).to_image();
                text.push('\n');
                text.push_str(&read_piece(&piece, reader)?);
            }
        }
    }

    Ok(text)
}

fn read_piece(image: &RgbImage, reader: &OcrEngine) -> Result<String> {
    let input = reader.prepare_input(ImageSource::from_bytes(image.as_raw(), image.dimensions())?)?;

    Ok(reader.get_text(&input)?)
}

// Works out where each piece starts. They overlap by at least a quarter, so anything cut off in one is whole in the next
fn split(length: u32, piece: u32) -> Vec<u32> {
    let last = length.saturating_sub(piece);
    let count = last.div_ceil(piece * 3 / 4);

    (0..=count).map(|index| last * index / count.max(1)).collect()
}

// Turns an image into a JPEG that's no larger than it's allowed to be, using the first frame if it's animated
fn shrink(request: &[u8]) -> Result<Value> {
    let (limit, file) = request.split_first_chunk().ok_or("There's nothing to shrink.")?;
    let limit = u32::from_be_bytes(*limit) as usize;
    let (mut image, _) = open(file)?;

    loop {
        let mut jpeg = Vec::new();
        JpegEncoder::new_with_quality(&mut jpeg, JPEG_QUALITY).encode_image(&image)?;

        if jpeg.len() <= limit {
            return Ok(json!({"jpeg": to_hex(&jpeg)}));
        }

        // Only lose as much detail as it has to, trying again if that wasn't quite enough
        image = resize(&image, (limit as f64 / jpeg.len() as f64).sqrt().min(0.98)).into_owned();
    }
}

// Makes an image smaller, or leaves it alone if it already is
fn resize(image: &RgbImage, scale: f64) -> Cow<'_, RgbImage> {
    if scale >= 1.0 {
        return Cow::Borrowed(image);
    }

    let [width, height] = [image.width(), image.height()].map(|length| ((f64::from(length) * scale) as u32).max(1));

    Cow::Owned(imageops::resize(image, width, height, FilterType::Triangle))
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

// Opens an image based on what's in it rather than what it says it is. See-through ones also come with a second copy on a different background
fn open(file: &[u8]) -> Result<(RgbImage, Option<RgbImage>)> {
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

    if !image.color().has_alpha() {
        return Ok((image.into_rgb8(), None));
    }

    let image = image.into_rgba8();

    // Most images that could be see-through aren't
    if image.pixels().all(|pixel| pixel[3] == 255) {
        return Ok((fill_in(&image, 0), None));
    }

    // Add up how bright everything is, as dark images show up best on white & light ones on black
    let (mut brightness, mut visible) = (0, 0);

    for pixel in image.pixels() {
        brightness += u64::from(pixel.to_luma()[0]) * u64::from(pixel[3]);
        visible += u64::from(pixel[3]);
    }

    let (first, second) = if brightness < visible * 128 { (255, 0) } else { (0, 255) };

    Ok((fill_in(&image, first), Some(fill_in(&image, second))))
}

// Puts an image on a plain background, which can be seen through any part of it that's see-through
fn fill_in(image: &RgbaImage, background: u32) -> RgbImage {
    RgbImage::from_fn(image.width(), image.height(), |x, y| {
        let [colours @ .., alpha] = image.get_pixel(x, y).0;
        let alpha = u32::from(alpha);

        Rgb(colours.map(|colour| ((u32::from(colour) * alpha + background * (255 - alpha)) / 255) as u8))
    })
}

// Turns what an image looks like into 64 bits, which stay nearly the same if it's resized or saved again
fn hash(image: &RgbImage, algorithm: HashAlg, simplify: bool) -> String {
    let config = HasherConfig::new().hash_size(8, 8).hash_alg(algorithm);
    let config = if simplify { config.preproc_dct() } else { config };

    to_hex(config.to_hasher().hash_image(image).as_bytes())
}

fn to_hex(bytes: &[u8]) -> String {
    bytes.iter().flat_map(|byte| [byte >> 4, byte & 15]).filter_map(|digit| char::from_digit(digit.into(), 16)).collect()
}
