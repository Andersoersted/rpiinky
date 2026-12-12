//! Delta counters avoid sleeping in any request path.
use inky_protocol::Metrics;
use std::{
    fs,
    time::{Duration, Instant},
};

#[derive(Default)]
pub struct Sampler {
    cpu: Option<(u64, u64)>,
    cached: Option<(Instant, Metrics)>,
}
impl Sampler {
    pub fn sample(&mut self) -> Metrics {
        if let Some((at, metrics)) = &self.cached {
            if at.elapsed() < Duration::from_secs(5) {
                return metrics.clone();
            }
        }
        let mut metrics = Metrics::default();
        if let Ok(stat) = fs::read_to_string("/proc/stat") {
            let fields: Vec<u64> = stat
                .lines()
                .next()
                .unwrap_or("")
                .split_whitespace()
                .skip(1)
                .take(8)
                .filter_map(|s| s.parse().ok())
                .collect();
            if fields.len() >= 5 {
                let current = (fields.iter().sum::<u64>(), fields[3] + fields[4]);
                if let Some(old) = self.cpu.replace(current) {
                    metrics.cpu = percent(
                        current.0.saturating_sub(old.0),
                        current.1.saturating_sub(old.1),
                    );
                }
            }
        }
        if let Ok(mem) = fs::read_to_string("/proc/meminfo") {
            let read = |field| {
                mem.lines()
                    .find_map(|s| s.strip_prefix(field))
                    .and_then(|s| s.split_whitespace().next()?.parse().ok())
            };
            if let (Some(total), Some(free)) = (read("MemTotal:"), read("MemAvailable:")) {
                metrics.memory = percent(total, free);
            }
        }
        let mut stat = std::mem::MaybeUninit::<libc::statvfs>::uninit();
        // SAFETY: "/" is NUL terminated, statvfs initializes stat on success.
        if unsafe { libc::statvfs(c"/".as_ptr(), stat.as_mut_ptr()) } == 0 {
            let stat = unsafe { stat.assume_init() };
            metrics.disk = percent(stat.f_blocks as _, stat.f_bavail as _);
        }
        self.cached = Some((Instant::now(), metrics.clone()));
        metrics
    }
}
fn percent(total: u64, free: u64) -> f32 {
    (1000. * total.saturating_sub(free) as f32 / total.max(1) as f32).round() / 10.
}
