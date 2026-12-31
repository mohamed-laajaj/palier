//! Server configuration, trusted proxy CIDR matching, and replay-context key derivation.

use std::net::IpAddr;
use std::time::Duration;

use ring::hmac;
use serde_json::Value;

use super::KEEP;

pub(super) const REPLAY_CONTEXT_DOMAIN: &[u8] = b"palier:replay-context:v1";
const LOCAL_ANON_CONTEXT_KEY: &[u8] = b"palier:replay-context-key:v1:none-local";
const JWT_HS256_CONTEXT_DOMAIN: &[u8] = b"palier:replay-context-key:v1:jwt-hs256";
const HEADERS_SECRET_CONTEXT_DOMAIN: &[u8] = b"palier:replay-context-key:v1:headers-proxy-secret";

fn derive_context_key(domain: &[u8], secret: &[u8]) -> hmac::Key {
    let kdf = hmac::Key::new(hmac::HMAC_SHA256, secret);
    let derived = hmac::sign(&kdf, domain);
    hmac::Key::new(hmac::HMAC_SHA256, derived.as_ref())
}

fn random_context_key() -> hmac::Key {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).expect("initialize replay context key");
    hmac::Key::new(hmac::HMAC_SHA256, &bytes)
}

pub(super) fn build_replay_context_key(config: &ServerConfig) -> hmac::Key {
    // A short legacy secret can still authenticate. Never use it to create
    // a persistent, browser-visible replay identifier.
    match config.auth_mode {
        AuthMode::None if config.local_only => {
            hmac::Key::new(hmac::HMAC_SHA256, LOCAL_ANON_CONTEXT_KEY)
        }
        AuthMode::Jwt if config.jwks.is_none() => match config.jwt_secret.as_deref() {
            Some(secret) if secret.len() >= 32 => {
                derive_context_key(JWT_HS256_CONTEXT_DOMAIN, secret.as_bytes())
            }
            _ => random_context_key(),
        },
        AuthMode::Headers => match config.proxy_secret.as_deref() {
            Some(secret) if secret.len() >= 32 => {
                derive_context_key(HEADERS_SECRET_CONTEXT_DOMAIN, secret.as_bytes())
            }
            _ => random_context_key(),
        },
        _ => random_context_key(),
    }
}

pub(super) fn update_context_field(ctx: &mut hmac::Context, bytes: &[u8]) {
    ctx.update(&(bytes.len() as u64).to_be_bytes());
    ctx.update(bytes);
}

pub(super) fn update_opt_context_field(ctx: &mut hmac::Context, value: Option<&str>) {
    match value {
        None => ctx.update(&[0]),
        Some(text) => {
            ctx.update(&[1]);
            update_context_field(ctx, text.as_bytes());
        }
    }
}

#[cfg(any(
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "openbsd",
    target_os = "netbsd",
    target_os = "dragonfly",
))]

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IpNet {
    pub addr: IpAddr,
    pub prefix: u8,
}

impl IpNet {
    pub fn parse(raw: &str) -> Result<Self, String> {
        let trimmed = raw.trim();
        if let Some((ip_part, pfx_part)) = trimmed.split_once('/') {
            let addr: IpAddr = ip_part
                .trim()
                .parse()
                .map_err(|_| format!("invalid IP address in CIDR {trimmed:?}"))?;
            let max_bits = match addr {
                IpAddr::V4(_) => 32,
                IpAddr::V6(_) => 128,
            };
            let prefix: u8 = pfx_part
                .trim()
                .parse()
                .map_err(|_| format!("invalid prefix length in CIDR {trimmed:?}"))?;
            if prefix > max_bits {
                return Err(format!(
                    "prefix length {prefix} out of range for {trimmed:?}"
                ));
            }
            Ok(Self { addr, prefix })
        } else {
            let addr: IpAddr = trimmed
                .parse()
                .map_err(|_| format!("invalid trusted proxy IP {trimmed:?}"))?;
            let prefix = match addr {
                IpAddr::V4(_) => 32,
                IpAddr::V6(_) => 128,
            };
            Ok(Self { addr, prefix })
        }
    }

    pub fn contains(&self, candidate: IpAddr) -> bool {
        match (self.addr, candidate) {
            (IpAddr::V4(net), IpAddr::V4(ip)) => {
                if self.prefix == 0 {
                    return true;
                }
                let mask = u32::MAX << (32 - self.prefix);
                (u32::from(net) & mask) == (u32::from(ip) & mask)
            }
            (IpAddr::V6(net), IpAddr::V6(ip)) => {
                if self.prefix == 0 {
                    return true;
                }
                let mask = u128::MAX << (128 - self.prefix);
                (u128::from(net) & mask) == (u128::from(ip) & mask)
            }
            _ => false,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum AuthMode {
    #[default]
    None,
    Headers,
    Jwt,
}

#[derive(Debug, Clone)]
pub struct ServerConfig {
    pub local_only: bool,
    pub max_sessions: usize,
    pub max_connections: usize,
    pub session_ttl: Duration,
    pub export_idle: Duration,
    pub ws_ping_interval: Duration,
    pub cancel_on_disconnect: bool,
    pub run_timeout: Option<Duration>,
    pub auth_mode: AuthMode,
    pub jwt_secret: Option<String>,
    pub jwks: Option<Value>,
    pub jwt_issuer: Option<String>,
    pub jwt_audience: Option<String>,
    pub jwt_require_exp: bool,
    pub base_path: String,
    pub frame_ancestors: Option<String>,
    pub metrics_token: Option<String>,
    pub trusted_proxies: Vec<IpNet>,
    pub proxy_secret: Option<String>,
    pub rate_limit_rps: f64,
    pub shutdown_grace: Duration,
}

impl ServerConfig {
    pub fn trusts_proxy_headers(&self, peer: Option<IpAddr>) -> bool {
        if !self.trusted_proxies.is_empty() {
            return peer.is_some_and(|ip| self.trusted_proxies.iter().any(|net| net.contains(ip)));
        }
        if self.local_only {
            return peer.is_none_or(|ip| ip.is_loopback());
        }
        self.proxy_secret.is_some()
    }
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self {
            local_only: true,
            max_sessions: 500,
            max_connections: 2048,
            session_ttl: KEEP,
            export_idle: Duration::from_secs(30),
            ws_ping_interval: Duration::from_secs(20),
            cancel_on_disconnect: true,
            run_timeout: None,
            auth_mode: AuthMode::None,
            jwt_secret: None,
            jwks: None,
            jwt_issuer: None,
            jwt_audience: None,
            jwt_require_exp: false,
            base_path: String::new(),
            frame_ancestors: None,
            metrics_token: None,
            trusted_proxies: Vec::new(),
            proxy_secret: None,
            rate_limit_rps: 0.0,
            shutdown_grace: Duration::from_secs(5),
        }
    }
}

