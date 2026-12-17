use anyhow::{Context, Result, bail};
use prost::Message;
use reqwest::blocking::Client;
use serde_json::Value;
use std::{fmt, io::Read, net::IpAddr, time::Duration};

static HTTP: std::sync::OnceLock<Client> = std::sync::OnceLock::new();

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorKind {
    Offline,
    Auth,
    TransientServer,
    Other,
}

#[derive(Debug)]
pub struct ApiError {
    pub kind: ErrorKind,
    pub message: String,
}

impl ApiError {
    pub fn new(kind: ErrorKind, message: impl Into<String>) -> Self {
        Self {
            kind,
            message: message.into(),
        }
    }
}

impl fmt::Display for ApiError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ApiError {}

pub fn classify_error(err: &anyhow::Error) -> ErrorKind {
    for cause in err.chain() {
        if let Some(api_err) = cause.downcast_ref::<ApiError>() {
            return api_err.kind;
        }
        if let Some(req_err) = cause.downcast_ref::<reqwest::Error>() {
            return classify_reqwest_error(req_err);
        }
    }
    ErrorKind::Other
}

pub fn is_offline_error(err: &anyhow::Error) -> bool {
    classify_error(err) == ErrorKind::Offline
}

fn classify_reqwest_error(err: &reqwest::Error) -> ErrorKind {
    if let Some(status) = err.status() {
        return classify_http_status(status.as_u16());
    }
    if err.is_timeout() || err.is_connect() || err.is_request() || err.is_body() {
        ErrorKind::Offline
    } else {
        ErrorKind::Other
    }
}

fn classify_http_status(code: u16) -> ErrorKind {
    match code {
        401 | 403 => ErrorKind::Auth,
        429 | 502 | 503 | 504 => ErrorKind::TransientServer,
        _ => ErrorKind::Other,
    }
}

pub fn is_loopback_url(url: &str) -> bool {
    let Ok(parsed) = reqwest::Url::parse(url) else {
        return false;
    };
    let Some(host) = parsed.host_str() else {
        return false;
    };
    if host.eq_ignore_ascii_case("localhost") {
        return true;
    }
    let trimmed = host.trim_start_matches('[').trim_end_matches(']');
    trimmed.parse::<IpAddr>().is_ok_and(|ip| ip.is_loopback())
}

pub fn api_base_is_loopback() -> bool {
    let base = std::env::var("DUSKY_CASTS_API_BASE")
        .unwrap_or_else(|_| "https://api.pocketcasts.com/".into());
    is_loopback_url(&base)
}

pub fn parse_ipv4_route_table(content: &str) -> bool {
    for line in content.lines().skip(1) {
        let mut cols = line.split_whitespace();
        let Some(iface) = cols.next() else { continue };
        if iface == "lo" {
            continue;
        }
        let Some(dest_hex) = cols.next() else {
            continue;
        };
        let _gateway = cols.next();
        let Some(flags_hex) = cols.next() else {
            continue;
        };
        let Some(mask_hex) = cols.nth(3) else {
            continue;
        };

        let Ok(flags) = u32::from_str_radix(flags_hex, 16) else {
            continue;
        };
        // RTF_UP = 0x1, RTF_REJECT = 0x200
        if (flags & 0x1) == 0 || (flags & 0x200) != 0 {
            continue;
        }
        let (Ok(dest_raw), Ok(mask_raw)) = (
            u32::from_str_radix(dest_hex, 16),
            u32::from_str_radix(mask_hex, 16),
        ) else {
            continue;
        };
        let dest_be = u32::from_be_bytes(dest_raw.to_ne_bytes());
        let mask_be = u32::from_be_bytes(mask_raw.to_ne_bytes());
        let is_default = dest_be == 0 && mask_be == 0;
        let is_split_default = mask_be == 0x8000_0000 && (dest_be == 0 || dest_be == 0x8000_0000);
        if is_default || is_split_default {
            return true;
        }
    }
    false
}

pub fn parse_ipv6_route_table(content: &str) -> bool {
    for line in content.lines() {
        let mut cols = line.split_whitespace();
        let Some(dest_hex) = cols.next() else {
            continue;
        };
        let Some(prefix_hex) = cols.next() else {
            continue;
        };
        let Some(flags_hex) = cols.nth(6) else {
            continue;
        };
        let Some(iface) = cols.next() else { continue };
        if iface == "lo" {
            continue;
        }
        let Ok(flags) = u32::from_str_radix(flags_hex, 16) else {
            continue;
        };
        // RTF_UP = 0x1, RTF_REJECT = 0x200
        if (flags & 0x1) == 0 || (flags & 0x200) != 0 {
            continue;
        }
        let Ok(prefix) = u32::from_str_radix(prefix_hex, 16) else {
            continue;
        };
        let is_default = prefix == 0 && dest_hex == "00000000000000000000000000000000";
        let is_split_default = prefix == 1
            && (dest_hex == "00000000000000000000000000000000"
                || dest_hex == "80000000000000000000000000000000");
        if is_default || is_split_default {
            return true;
        }
    }
    false
}

pub fn has_default_route() -> bool {
    let v4 = std::fs::read_to_string("/proc/net/route").ok();
    if v4.as_deref().is_some_and(parse_ipv4_route_table) {
        return true;
    }
    let v6 = std::fs::read_to_string("/proc/net/ipv6_route").ok();
    if v6.as_deref().is_some_and(parse_ipv6_route_table) {
        return true;
    }
    // If neither procfs route table is readable (e.g. restricted sandbox), fail open.
    v4.is_none() && v6.is_none()
}

#[derive(Clone)]
pub struct Api {
    pub http: Client,
    pub base: String,
    pub cache: String,
    pub token: String,
}

impl Api {
    pub fn new(token: String) -> Result<Self> {
        let http = if let Some(client) = HTTP.get() {
            client.clone()
        } else {
            let client = Client::builder()
                .connect_timeout(Duration::from_secs(10))
                .timeout(Duration::from_secs(45))
                .user_agent(concat!(
                    "DuskyCasts/",
                    env!("CARGO_PKG_VERSION"),
                    " (Linux)"
                ))
                .build()?;
            let _ = HTTP.set(client);
            HTTP.get().expect("HTTP pool initialized").clone()
        };
        Ok(Self {
            http,
            base: std::env::var("DUSKY_CASTS_API_BASE")
                .unwrap_or("https://api.pocketcasts.com/".into()),
            cache: std::env::var("DUSKY_CASTS_CACHE_BASE")
                .unwrap_or("https://cache.pocketcasts.com/".into()),
            token,
        })
    }

    pub fn has_route(&self) -> bool {
        is_loopback_url(&self.base) || has_default_route()
    }

    pub fn post<Q: Message, R: Message + Default>(
        &self,
        path: &str,
        request: &Q,
    ) -> Result<Option<R>> {
        let mut req = self
            .http
            .post(format!(
                "{}{path}",
                self.base.trim_end_matches('/').to_owned() + "/"
            ))
            .header("Content-Type", "application/octet-stream")
            .header("Accept", "application/octet-stream")
            .body(request.encode_to_vec());
        if !self.token.is_empty() {
            req = req.bearer_auth(&self.token);
        }
        let response = req.send().map_err(|e| {
            ApiError::new(
                classify_reqwest_error(&e),
                format!("{path}: connection failed"),
            )
        })?;
        let status = response.status();
        let code = status.as_u16();
        if code == 304 {
            return Ok(None);
        }
        if !status.is_success() {
            // Do not include arbitrary response bodies: proxies may echo credentials.
            let kind = classify_http_status(code);
            let msg = format!(
                "{path}: HTTP {code}{}",
                if matches!(code, 401 | 403) {
                    "; sign in again"
                } else {
                    ""
                }
            );
            return Err(ApiError::new(kind, msg).into());
        }
        let mut bytes = Vec::new();
        response
            .take(64 * 1024 * 1024 + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| {
                ApiError::new(
                    ErrorKind::Offline,
                    format!("{path}: connection interrupted"),
                )
            })?;
        if bytes.len() > 64 * 1024 * 1024 {
            bail!("{path}: response exceeds 64 MiB")
        }
        Ok(Some(R::decode(bytes.as_slice()).with_context(|| {
            format!("{path}: invalid protobuf response")
        })?))
    }

    pub fn login(
        &self,
        email: String,
        password: String,
    ) -> Result<crate::wire::api::UserLoginResponse> {
        use crate::wire::api::*;
        let request = UserLoginRequest {
            email,
            password,
            scope: "mobile".into(),
            v: env!("CARGO_PKG_VERSION").into(),
            m: "Linux".into(),
            av: "2".into(),
            f: "0".into(),
            l: "en".into(),
            ..Default::default()
        };
        let mut response: UserLoginResponse = self
            .post("user/login", &request)?
            .context("Login returned no account")?;
        if response.token.is_empty() {
            bail!("Login returned no token")
        }
        if response.email.is_empty() {
            response.email = request.email;
        }
        Ok(response)
    }

    pub fn json_get(&self, url: &str, authenticated: bool) -> Result<Value> {
        self.json_get_timeout(url, authenticated, Duration::from_secs(45))
    }

    fn json_get_timeout(&self, url: &str, authenticated: bool, timeout: Duration) -> Result<Value> {
        let mut req = self.http.get(url).timeout(timeout);
        if authenticated {
            req = req.bearer_auth(&self.token)
        }
        let response = req.send().map_err(|e| {
            ApiError::new(classify_reqwest_error(&e), format!("Request failed: {e}"))
        })?;
        let status = response.status();
        if !status.is_success() {
            let code = status.as_u16();
            return Err(ApiError::new(classify_http_status(code), format!("HTTP {code}")).into());
        }
        let mut bytes = Vec::new();
        response
            .take(64 * 1024 * 1024 + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| ApiError::new(ErrorKind::Offline, "Connection interrupted"))?;
        anyhow::ensure!(
            bytes.len() <= 64 * 1024 * 1024,
            "JSON response exceeds 64 MiB"
        );
        Ok(serde_json::from_slice(&bytes)?)
    }

    pub fn podcast(&self, id: &str) -> Result<Value> {
        self.json_get_timeout(
            &format!(
                "{}/mobile/podcast/full/{}",
                self.cache.trim_end_matches('/'),
                segment(id)
            ),
            true,
            Duration::from_secs(45),
        )
    }

    pub fn historical(&self, podcast: &str, episode: &str) -> Result<Value> {
        self.json_get_timeout(
            &format!(
                "{}/mobile/podcast/findbyepisode/{}/{}",
                self.cache.trim_end_matches('/'),
                segment(podcast),
                segment(episode)
            ),
            true,
            Duration::from_secs(5),
        )
    }
}

fn segment(s: &str) -> String {
    reqwest::Url::parse("https://cache.invalid/")
        .map(|mut u| {
            u.path_segments_mut().unwrap().push(s);
            u.path().trim_start_matches('/').to_owned()
        })
        .unwrap()
}
