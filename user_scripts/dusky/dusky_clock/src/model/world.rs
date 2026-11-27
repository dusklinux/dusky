//! Offline IANA world clock directory, search ranking, day-phase cues, and offset formatting.
//!
//! Backed entirely by `chrono-tz` (`TZ_VARIANTS`) with zero network calls.

use crate::model::format_clock_parts;
use crate::storage::SavedWorldZone;
use chrono::{DateTime, Local, NaiveDate, Offset, TimeZone, Timelike};
use chrono_tz::{TZ_VARIANTS, Tz};

pub const QUICK_ADD_ZONES: &[(&str, &str)] = &[
    ("UTC", "UTC"),
    ("America/New_York", "New York"),
    ("Europe/London", "London"),
    ("Asia/Tokyo", "Tokyo"),
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DayPhase {
    Dawn,
    Day,
    Dusk,
    Night,
}

impl DayPhase {
    pub fn from_hour(hour: u32) -> Self {
        match hour % 24 {
            5..=6 => Self::Dawn,
            7..=17 => Self::Day,
            18..=19 => Self::Dusk,
            _ => Self::Night,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Dawn => "Dawn",
            Self::Day => "Day",
            Self::Dusk => "Dusk",
            Self::Night => "Night",
        }
    }

    pub fn icon_name(self) -> &'static str {
        match self {
            Self::Dawn | Self::Day => "sun",
            Self::Dusk | Self::Night => "moon",
        }
    }

    pub fn is_daytime(self) -> bool {
        matches!(self, Self::Dawn | Self::Day)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorldZone {
    pub tz: Tz,
    pub custom_label: Option<String>,
}

impl WorldZone {
    pub fn new(tz: Tz, custom_label: Option<String>) -> Self {
        let custom_label = custom_label.and_then(|s| {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                None
            } else {
                Some(trimmed.to_string())
            }
        });
        Self { tz, custom_label }
    }

    pub fn display_city(&self) -> String {
        if let Some(label) = &self.custom_label {
            return label.clone();
        }
        format_city_name(self.tz.name())
    }

    pub fn region_label(&self) -> String {
        format_region_name(self.tz.name())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorldClockSnapshot {
    pub tz: Tz,
    pub tz_id: &'static str,
    pub city: String,
    pub region: String,
    pub time_hm: String,
    pub seconds: String,
    pub meridiem: Option<&'static str>,
    pub tz_abbr: String,
    pub day_relation: String,
    pub offset_relation: String,
    pub day_phase: DayPhase,
}

#[derive(Debug, Clone)]
pub struct ZoneIndexEntry {
    pub tz: Tz,
    pub iana: &'static str,
    pub city: String,
    pub region: String,
    search_city: String,
    search_iana: String,
    search_full: String,
    is_canonical: bool,
}

pub struct WorldClockStore {
    pub zones: Vec<WorldZone>,
    index: Vec<ZoneIndexEntry>,
}

impl WorldClockStore {
    pub fn from_saved(saved: &[SavedWorldZone]) -> Self {
        let mut zones = Vec::with_capacity(saved.len());
        for item in saved {
            if let Ok(tz) = item.tz_id.trim().parse::<Tz>()
                && !zones.iter().any(|existing: &WorldZone| existing.tz == tz)
            {
                zones.push(WorldZone::new(tz, item.custom_label.clone()));
            }
        }
        Self {
            zones,
            index: build_zone_index(),
        }
    }

    pub fn to_saved(&self) -> Vec<SavedWorldZone> {
        self.zones
            .iter()
            .map(|zone| SavedWorldZone {
                tz_id: zone.tz.name().to_string(),
                custom_label: zone.custom_label.clone(),
            })
            .collect()
    }

    pub fn has_zone(&self, tz: Tz) -> bool {
        self.zones.iter().any(|zone| zone.tz == tz)
    }

    pub fn add_zone(&mut self, tz_id: &str) -> bool {
        let Ok(tz) = tz_id.trim().parse::<Tz>() else {
            return false;
        };
        self.add_tz(tz)
    }

    pub fn add_tz(&mut self, tz: Tz) -> bool {
        if self.has_zone(tz) {
            return false;
        }
        self.zones.push(WorldZone::new(tz, None));
        true
    }

    pub fn remove_zone(&mut self, tz: Tz) -> bool {
        let before = self.zones.len();
        self.zones.retain(|zone| zone.tz != tz);
        self.zones.len() != before
    }

    pub fn move_up(&mut self, index: usize) -> bool {
        if index == 0 || index >= self.zones.len() {
            return false;
        }
        self.zones.swap(index - 1, index);
        true
    }

    pub fn move_down(&mut self, index: usize) -> bool {
        if index + 1 >= self.zones.len() {
            return false;
        }
        self.zones.swap(index, index + 1);
        true
    }

    pub fn search(&self, query: &str, limit: usize) -> Vec<&ZoneIndexEntry> {
        if limit == 0 {
            return Vec::new();
        }
        let normalized = query.trim().to_ascii_lowercase().replace('_', " ");
        if normalized.is_empty() {
            const FEATURED: &[&str] = &[
                "UTC",
                "America/New_York",
                "America/Los_Angeles",
                "America/Chicago",
                "Europe/London",
                "Europe/Paris",
                "Europe/Berlin",
                "Asia/Dubai",
                "Asia/Kolkata",
                "Asia/Singapore",
                "Asia/Tokyo",
                "Australia/Sydney",
            ];
            let mut results = Vec::with_capacity(limit.min(FEATURED.len()));
            for &iana in FEATURED {
                if let Some(entry) = self.index.iter().find(|e| e.iana == iana) {
                    results.push(entry);
                    if results.len() >= limit {
                        break;
                    }
                }
            }
            return results;
        }

        let tokens: Vec<&str> = normalized.split_whitespace().collect();
        let mut ranked: Vec<(u8, bool, &ZoneIndexEntry)> = Vec::new();

        for entry in &self.index {
            if !tokens.iter().all(|tok| entry.search_full.contains(tok)) {
                continue;
            }
            let tier = if entry.search_city == normalized || entry.search_iana == normalized {
                0
            } else if entry.search_city.starts_with(&normalized) {
                1
            } else if entry.search_city.contains(&normalized) {
                2
            } else if entry.search_iana.starts_with(&normalized) {
                3
            } else {
                4
            };
            ranked.push((tier, !entry.is_canonical, entry));
        }

        ranked.sort_by(|a, b| {
            a.0.cmp(&b.0)
                .then_with(|| a.1.cmp(&b.1))
                .then_with(|| a.2.city.len().cmp(&b.2.city.len()))
                .then_with(|| a.2.iana.cmp(b.2.iana))
        });

        ranked.into_iter().take(limit).map(|(_, _, e)| e).collect()
    }

    /// Returns the IANA identifier of the highest-ranked search match not yet added.
    pub fn first_unadded_match(&self, query: &str) -> Option<&'static str> {
        self.search(query, 32)
            .into_iter()
            .find(|entry| !self.has_zone(entry.tz))
            .map(|entry| entry.iana)
    }

    pub fn snapshot_all(
        &self,
        local_now: DateTime<Local>,
        use_24h: bool,
    ) -> Vec<WorldClockSnapshot> {
        self.zones
            .iter()
            .map(|zone| {
                snapshot_zone_against(zone.tz, zone.custom_label.as_deref(), local_now, use_24h)
            })
            .collect()
    }
}

pub fn snapshot_zone_against<RefTz: TimeZone>(
    tz: Tz,
    custom_label: Option<&str>,
    reference: DateTime<RefTz>,
    use_24h: bool,
) -> WorldClockSnapshot {
    let target = reference.with_timezone(&tz);
    let (time_hm, meridiem) =
        format_clock_parts(target.hour() as u8, target.minute() as u8, None, use_24h);
    let seconds = format!("{:02}", target.second().min(59));

    let ref_offset_secs = reference.offset().fix().local_minus_utc() as i64;
    let target_offset_secs = target.offset().fix().local_minus_utc() as i64;
    let diff_secs = target_offset_secs - ref_offset_secs;

    let city = custom_label
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| format_city_name(tz.name()));

    WorldClockSnapshot {
        tz,
        tz_id: tz.name(),
        city,
        region: format_region_name(tz.name()),
        time_hm,
        seconds,
        meridiem,
        tz_abbr: target.format("%Z").to_string(),
        day_relation: format_day_relation(target.date_naive(), reference.date_naive()),
        offset_relation: format_offset_diff(diff_secs),
        day_phase: DayPhase::from_hour(target.hour()),
    }
}

pub fn format_offset_diff(diff_secs: i64) -> String {
    let total_mins = diff_secs / 60;
    if total_mins == 0 {
        return "Same time".to_string();
    }
    let sign = if total_mins > 0 { '+' } else { '-' };
    let abs_mins = total_mins.unsigned_abs();
    let hours = abs_mins / 60;
    let mins = abs_mins % 60;
    match (hours, mins) {
        (h, 0) => format!("{sign}{h}h"),
        (0, m) => format!("{sign}{m}m"),
        (h, m) => format!("{sign}{h}h {m}m"),
    }
}

pub fn format_day_relation(zone_date: NaiveDate, ref_date: NaiveDate) -> String {
    let diff_days = zone_date.signed_duration_since(ref_date).num_days();
    match diff_days {
        -1 => "Yesterday".to_string(),
        0 => "Today".to_string(),
        1 => "Tomorrow".to_string(),
        _ => zone_date.format("%a, %b %-d").to_string(),
    }
}

pub fn format_city_name(iana: &str) -> String {
    iana.rsplit('/')
        .next()
        .unwrap_or(iana)
        .replace('_', " ")
}

pub fn format_region_name(iana: &str) -> String {
    match iana.rsplit_once('/') {
        Some((prefix, _)) => prefix.replace('/', " · ").replace('_', " "),
        None => "Global".to_string(),
    }
}

fn is_canonical_iana(iana: &str) -> bool {
    if iana == "UTC" {
        return true;
    }
    iana.contains('/')
        && !iana.starts_with("Etc/")
        && !iana.starts_with("SystemV/")
        && !iana.starts_with("US/")
        && !iana.starts_with("Canada/")
        && !iana.starts_with("Mexico/")
        && !iana.starts_with("Brazil/")
        && !iana.starts_with("Chile/")
}

fn build_zone_index() -> Vec<ZoneIndexEntry> {
    TZ_VARIANTS
        .iter()
        .map(|&tz| {
            let iana = tz.name();
            let city = format_city_name(iana);
            let region = format_region_name(iana);
            let search_city = city.to_ascii_lowercase();
            let search_iana = iana.to_ascii_lowercase().replace('_', " ");
            let search_full = format!("{search_city} {search_iana}");
            ZoneIndexEntry {
                tz,
                iana,
                city,
                region,
                search_city,
                search_iana,
                search_full,
                is_canonical: is_canonical_iana(iana),
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Utc;

    #[test]
    fn day_phase_classifies_all_hours_and_metadata() {
        for hour in 0..=4 {
            assert_eq!(DayPhase::from_hour(hour), DayPhase::Night);
        }
        for hour in 5..=6 {
            assert_eq!(DayPhase::from_hour(hour), DayPhase::Dawn);
        }
        for hour in 7..=17 {
            assert_eq!(DayPhase::from_hour(hour), DayPhase::Day);
        }
        for hour in 18..=19 {
            assert_eq!(DayPhase::from_hour(hour), DayPhase::Dusk);
        }
        for hour in 20..=23 {
            assert_eq!(DayPhase::from_hour(hour), DayPhase::Night);
        }

        assert_eq!(DayPhase::Dawn.label(), "Dawn");
        assert_eq!(DayPhase::Day.label(), "Day");
        assert_eq!(DayPhase::Dusk.label(), "Dusk");
        assert_eq!(DayPhase::Night.label(), "Night");

        assert_eq!(DayPhase::Dawn.icon_name(), "sun");
        assert_eq!(DayPhase::Day.icon_name(), "sun");
        assert_eq!(DayPhase::Dusk.icon_name(), "moon");
        assert_eq!(DayPhase::Night.icon_name(), "moon");

        assert!(DayPhase::Dawn.is_daytime());
        assert!(DayPhase::Day.is_daytime());
        assert!(!DayPhase::Dusk.is_daytime());
        assert!(!DayPhase::Night.is_daytime());
    }

    #[test]
    fn offset_formatting_handles_zero_whole_half_and_subhour_offsets() {
        assert_eq!(format_offset_diff(0), "Same time");
        assert_eq!(format_offset_diff(5 * 3600 + 30 * 60), "+5h 30m");
        assert_eq!(format_offset_diff(-4 * 3600), "-4h");
        assert_eq!(format_offset_diff(45 * 60), "+45m");
        assert_eq!(format_offset_diff(-(9 * 3600 + 30 * 60)), "-9h 30m");
    }

    #[test]
    fn day_relation_handles_international_date_line_two_day_gap() {
        // 2026-11-27 10:30 UTC is:
        // - Pacific/Pago_Pago (UTC-11): 2026-11-26 23:30 (Night)
        // - Pacific/Kiritimati (UTC+14): 2026-11-28 00:30 (+2 days from Pago Pago, Night)
        let utc_instant = Utc.with_ymd_and_hms(2026, 11, 27, 10, 30, 0).unwrap();
        let pago_pago = utc_instant.with_timezone(&Tz::Pacific__Pago_Pago);
        let kiritimati = utc_instant.with_timezone(&Tz::Pacific__Kiritimati);

        let snap_forward = snapshot_zone_against(Tz::Pacific__Kiritimati, None, pago_pago, true);
        assert_eq!(snap_forward.offset_relation, "+25h");
        assert_eq!(snap_forward.day_relation, "Sat, Nov 28");
        assert_eq!(snap_forward.day_phase, DayPhase::Night);

        let snap_backward = snapshot_zone_against(Tz::Pacific__Pago_Pago, None, kiritimati, true);
        assert_eq!(snap_backward.offset_relation, "-25h");
        assert_eq!(snap_backward.day_relation, "Thu, Nov 26");
        assert_eq!(snap_backward.day_phase, DayPhase::Night);

        let snap_same = snapshot_zone_against(Tz::UTC, None, utc_instant, true);
        assert_eq!(snap_same.offset_relation, "Same time");
        assert_eq!(snap_same.day_relation, "Today");
        assert_eq!(snap_same.day_phase, DayPhase::Day);
    }

    #[test]
    fn search_ranks_canonical_cities_first_and_first_unadded_skips_existing() {
        let mut store = WorldClockStore::from_saved(&[]);

        let tokyo = store.search("tokyo", 5);
        assert_eq!(tokyo[0].iana, "Asia/Tokyo");

        let ny = store.search("new york", 5);
        assert_eq!(ny[0].iana, "America/New_York");

        let utc = store.search("UTC", 5);
        assert_eq!(utc[0].iana, "UTC");

        let kolkata = store.search("asia kolk", 5);
        assert_eq!(kolkata[0].iana, "Asia/Kolkata");

        assert_eq!(store.first_unadded_match(""), Some("UTC"));
        assert!(store.add_zone("UTC"));
        assert_eq!(store.first_unadded_match(""), Some("America/New_York"));
        assert_eq!(store.first_unadded_match("tokyo"), Some("Asia/Tokyo"));
        assert!(store.add_zone("Asia/Tokyo"));
        assert_eq!(store.first_unadded_match("asia/tokyo"), None);
    }

    #[test]
    fn zone_list_deduplicates_reorders_and_persists() {
        let mut store = WorldClockStore::from_saved(&[]);
        assert!(store.add_zone("Asia/Tokyo"));
        assert!(!store.add_zone("Asia/Tokyo"));
        assert!(store.add_zone("Europe/London"));
        assert!(!store.add_zone("Mars/Olympus"));

        assert_eq!(store.zones[0].tz, Tz::Asia__Tokyo);
        assert_eq!(store.zones[1].tz, Tz::Europe__London);

        assert!(!store.move_up(0));
        assert!(store.move_up(1));
        assert_eq!(store.zones[0].tz, Tz::Europe__London);

        assert!(store.move_down(0));
        assert!(!store.move_down(1));
        assert_eq!(store.zones[0].tz, Tz::Asia__Tokyo);

        assert!(store.remove_zone(Tz::Asia__Tokyo));
        assert!(!store.remove_zone(Tz::Asia__Tokyo));
        assert_eq!(store.to_saved().len(), 1);
    }
}
