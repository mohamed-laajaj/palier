//! Request authentication: trusted reverse-proxy headers and HS256/RS256 JWT verification.

use std::net::IpAddr;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use axum::http::{HeaderMap, StatusCode, header};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::app::{AuthMode, ServerConfig};
use crate::frames::UserInfo;

use super::MAX_EXPIRY_STEP;

#[derive(Clone, Copy, Debug)]
pub(super) struct ConnectionDeadline {
    exp_secs: u64,
    /// Monotonic anchor for timer waits; `None` if `exp_secs` exceeds `Instant` range.
    monotonic: Option<tokio::time::Instant>,
}

impl ConnectionDeadline {
    pub(super) fn from_exp(exp_secs: u64, now_since_epoch: Duration) -> Self {
        let remaining = Duration::from_secs(exp_secs).saturating_sub(now_since_epoch);
        let monotonic = tokio::time::Instant::now().checked_add(remaining);
        Self {
            exp_secs,
            monotonic,
        }
    }

    pub(super) fn is_expired(&self) -> bool {
        if let Some(deadline) = self.monotonic
            && tokio::time::Instant::now() >= deadline
        {
            return true;
        }
        let now_since_epoch = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or(Duration::ZERO);
        now_since_epoch >= Duration::from_secs(self.exp_secs)
    }

    async fn wait_expired(self) {
        loop {
            if self.is_expired() {
                return;
            }
            let remaining = match self.monotonic {
                Some(deadline) => deadline.saturating_duration_since(tokio::time::Instant::now()),
                None => {
                    let now_epoch = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .unwrap_or(Duration::ZERO);
                    Duration::from_secs(self.exp_secs).saturating_sub(now_epoch)
                }
            };
            if remaining.is_zero() {
                return;
            }
            // Cap each sleep to 24 h so very large `exp` values stay well inside
            // Tokio's timer-wheel limit and long-lived connections re-check wall time.
            tokio::time::sleep(remaining.min(MAX_EXPIRY_STEP)).await;
        }
    }
}

#[derive(Clone, Debug)]
pub(super) enum ConnectionExpiry {
    Never,
    Deadline(ConnectionDeadline),
    #[cfg(test)]
    Manual(tokio::sync::watch::Receiver<bool>),
}

impl ConnectionExpiry {
    pub(super) fn is_expired(&self) -> bool {
        match self {
            Self::Never => false,
            Self::Deadline(deadline) => deadline.is_expired(),
            #[cfg(test)]
            Self::Manual(rx) => *rx.borrow(),
        }
    }

    pub(super) async fn wait_expired(&mut self) {
        match self {
            Self::Never => std::future::pending::<()>().await,
            Self::Deadline(deadline) => (*deadline).wait_expired().await,
            #[cfg(test)]
            Self::Manual(rx) => {
                let failed = rx.wait_for(|&expired| expired).await.is_err();
                if failed {
                    std::future::pending::<()>().await;
                }
            }
        }
    }
}

pub(super) struct AuthContext {
    pub(super) user: Option<UserInfo>,
    pub(super) expiry: ConnectionExpiry,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum CloseReason {
    Normal,
    Oversize,
    TokenExpired,
}

/// Extract authenticated user metadata according to `config.auth_mode` and verified peer IP.
#[cfg(test)]
pub fn extract_user(
    config: &ServerConfig,
    headers: &HeaderMap,
) -> Result<Option<UserInfo>, StatusCode> {
    extract_user_with_peer(config, headers, None)
}

pub(super) fn extract_auth_with_peer(
    config: &ServerConfig,
    headers: &HeaderMap,
    peer_ip: Option<IpAddr>,
) -> Result<AuthContext, StatusCode> {
    match config.auth_mode {
        AuthMode::None => Ok(AuthContext {
            user: None,
            expiry: ConnectionExpiry::Never,
        }),
        AuthMode::Headers => {
            if !config.trusts_proxy_headers(peer_ip) {
                return Err(StatusCode::FORBIDDEN);
            }
            if let Some(ref secret) = config.proxy_secret {
                let supplied =
                    header_str(headers, &["x-palier-proxy-secret"]).ok_or(StatusCode::FORBIDDEN)?;
                if !ct_eq(supplied.as_bytes(), secret.as_bytes()) {
                    return Err(StatusCode::FORBIDDEN);
                }
            }
            Ok(AuthContext {
                user: Some(extract_user_from_headers(headers)),
                expiry: ConnectionExpiry::Never,
            })
        }
        AuthMode::Jwt => {
            let token = extract_jwt_token(headers).ok_or(StatusCode::UNAUTHORIZED)?;
            let now_since_epoch = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or(Duration::ZERO);
            let (user, expires_at) = verify_jwt(&token, config, now_since_epoch.as_secs())?;
            let expiry = match expires_at {
                Some(exp_secs) => ConnectionExpiry::Deadline(ConnectionDeadline::from_exp(
                    exp_secs,
                    now_since_epoch,
                )),
                None => ConnectionExpiry::Never,
            };
            Ok(AuthContext {
                user: Some(user),
                expiry,
            })
        }
    }
}

pub fn extract_user_with_peer(
    config: &ServerConfig,
    headers: &HeaderMap,
    peer_ip: Option<IpAddr>,
) -> Result<Option<UserInfo>, StatusCode> {
    extract_auth_with_peer(config, headers, peer_ip).map(|auth| auth.user)
}

pub(super) fn header_str<'a>(headers: &'a HeaderMap, names: &[&str]) -> Option<&'a str> {
    for name in names {
        if let Some(val) = headers.get(*name).and_then(|v| v.to_str().ok()) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return Some(trimmed);
            }
        }
    }
    None
}

fn extract_user_from_headers(headers: &HeaderMap) -> UserInfo {
    let raw_id = header_str(headers, &["x-forwarded-user", "x-auth-request-user"]);
    let raw_email = header_str(headers, &["x-forwarded-email", "x-auth-request-email"]);
    let raw_name = header_str(
        headers,
        &[
            "x-forwarded-preferred-username",
            "x-auth-request-preferred-username",
            "x-forwarded-name",
        ],
    );
    let raw_groups = header_str(
        headers,
        &[
            "x-forwarded-groups",
            "x-auth-request-groups",
            "x-forwarded-roles",
        ],
    );

    if raw_id.is_none() && raw_email.is_none() {
        return UserInfo::default();
    }

    let id = raw_id.or(raw_email).unwrap_or_default().to_owned();
    let email = raw_email.unwrap_or_default().to_owned();
    let name = raw_name.map(str::to_owned).unwrap_or_else(|| id.clone());
    let roles = raw_groups
        .map(|g| {
            g.split([',', ';'])
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();

    UserInfo {
        authenticated: true,
        id,
        email,
        name,
        roles,
    }
}

pub(super) fn extract_jwt_token(headers: &HeaderMap) -> Option<String> {
    if let Some(auth) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
    {
        let trimmed = auth.trim();
        if trimmed.len() > 7 && trimmed[..7].eq_ignore_ascii_case("bearer ") {
            let tok = trimmed[7..].trim();
            if !tok.is_empty() {
                return Some(tok.to_owned());
            }
        }
    }
    if let Some(cookie_hdr) = headers.get(header::COOKIE).and_then(|v| v.to_str().ok()) {
        for part in cookie_hdr.split(';') {
            if let Some((k, v)) = part.trim().split_once('=')
                && k.trim() == "palier_token"
            {
                let tok = v.trim();
                if !tok.is_empty() {
                    return Some(tok.to_owned());
                }
            }
        }
    }
    None
}

pub(super) fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    const BLOCK_SIZE: usize = 64;
    let mut key_block = [0u8; BLOCK_SIZE];
    if key.len() > BLOCK_SIZE {
        let hashed = Sha256::digest(key);
        key_block[..32].copy_from_slice(&hashed);
    } else {
        key_block[..key.len()].copy_from_slice(key);
    }
    let mut ipad = [0x36u8; BLOCK_SIZE];
    let mut opad = [0x5cu8; BLOCK_SIZE];
    for i in 0..BLOCK_SIZE {
        ipad[i] ^= key_block[i];
        opad[i] ^= key_block[i];
    }
    let mut inner = Sha256::new();
    inner.update(ipad);
    inner.update(msg);
    let inner_hash = inner.finalize();

    let mut outer = Sha256::new();
    outer.update(opad);
    outer.update(inner_hash);
    outer.finalize().into()
}

pub(super) fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

pub(super) fn base64url_decode(input: &str) -> Option<Vec<u8>> {
    let s = input.trim_end_matches('=');
    let bytes = s.as_bytes();
    if bytes.len() % 4 == 1 {
        return None;
    }
    let val = |b: u8| -> Option<u8> {
        match b {
            b'A'..=b'Z' => Some(b - b'A'),
            b'a'..=b'z' => Some(b - b'a' + 26),
            b'0'..=b'9' => Some(b - b'0' + 52),
            b'-' => Some(62),
            b'_' => Some(63),
            _ => None,
        }
    };
    let mut out = Vec::with_capacity((bytes.len() * 3) / 4);
    let mut i = 0;
    while i + 4 <= bytes.len() {
        let a = val(bytes[i])?;
        let b = val(bytes[i + 1])?;
        let c = val(bytes[i + 2])?;
        let d = val(bytes[i + 3])?;
        out.push((a << 2) | (b >> 4));
        out.push((b << 4) | (c >> 2));
        out.push((c << 6) | d);
        i += 4;
    }
    match bytes.len() - i {
        0 => {}
        2 => {
            let a = val(bytes[i])?;
            let b = val(bytes[i + 1])?;
            out.push((a << 2) | (b >> 4));
        }
        3 => {
            let a = val(bytes[i])?;
            let b = val(bytes[i + 1])?;
            let c = val(bytes[i + 2])?;
            out.push((a << 2) | (b >> 4));
            out.push((b << 4) | (c >> 2));
        }
        _ => return None,
    }
    Some(out)
}

pub(super) fn verify_jwt(
    token: &str,
    config: &ServerConfig,
    now_secs: u64,
) -> Result<(UserInfo, Option<u64>), StatusCode> {
    let mut parts = token.split('.');
    let header_b64 = parts.next().ok_or(StatusCode::UNAUTHORIZED)?;
    let payload_b64 = parts.next().ok_or(StatusCode::UNAUTHORIZED)?;
    let sig_b64 = parts.next().ok_or(StatusCode::UNAUTHORIZED)?;
    if parts.next().is_some() {
        return Err(StatusCode::UNAUTHORIZED);
    }

    let header_bytes = base64url_decode(header_b64).ok_or(StatusCode::UNAUTHORIZED)?;
    let payload_bytes = base64url_decode(payload_b64).ok_or(StatusCode::UNAUTHORIZED)?;
    let sig_bytes = base64url_decode(sig_b64).ok_or(StatusCode::UNAUTHORIZED)?;

    let header_val: Value =
        serde_json::from_slice(&header_bytes).map_err(|_| StatusCode::UNAUTHORIZED)?;
    let denied = StatusCode::UNAUTHORIZED;
    if header_val.get("crit").is_some() {
        return Err(denied);
    }
    let input = format!("{header_b64}.{payload_b64}");
    match (&config.jwks, &config.jwt_secret, header_val["alg"].as_str()) {
        (None, Some(secret), Some("HS256")) if !secret.is_empty() => {
            if !ct_eq(
                &sig_bytes,
                &hmac_sha256(secret.as_bytes(), input.as_bytes()),
            ) {
                return Err(denied);
            }
        }
        (Some(set), None, Some("RS256")) => {
            let kid = header_val["kid"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or(denied)?;
            let mut candidates = set["keys"]
                .as_array()
                .ok_or(denied)?
                .iter()
                .filter(|k| k["kid"] == kid);
            let key = candidates.next().ok_or(denied)?;
            if candidates.next().is_some()
                || key["kty"] != "RSA"
                || key.get("alg").is_some_and(|v| v != "RS256")
                || key.get("use").is_some_and(|v| v != "sig")
                || key.get("key_ops").is_some_and(|v| {
                    !v.as_array()
                        .is_some_and(|ops| ops.iter().any(|op| op == "verify"))
                })
            {
                return Err(denied);
            }
            let part = |name: &str| key[name].as_str().and_then(base64url_decode).ok_or(denied);
            ring::signature::RsaPublicKeyComponents {
                n: part("n")?,
                e: part("e")?,
            }
            .verify(
                &ring::signature::RSA_PKCS1_2048_8192_SHA256,
                input.as_bytes(),
                &sig_bytes,
            )
            .map_err(|_| denied)?;
        }
        _ => return Err(denied),
    }

    let claims: serde_json::Map<String, Value> =
        serde_json::from_slice(&payload_bytes).map_err(|_| StatusCode::UNAUTHORIZED)?;

    if (config.jwks.is_some() || config.jwt_require_exp) && !claims.contains_key("exp") {
        return Err(denied);
    }
    if let Some(issuer) = &config.jwt_issuer
        && claims.get("iss").and_then(Value::as_str) != Some(issuer)
    {
        return Err(denied);
    }
    if let Some(aud) = &config.jwt_audience
        && !claims
            .get("aud")
            .is_some_and(|v| v == aud || v.as_array().is_some_and(|a| a.iter().any(|s| s == aud)))
    {
        return Err(denied);
    }
    let mut expires_at = None;
    if let Some(exp) = claims.get("exp") {
        let exp_secs = exp
            .as_u64()
            .or_else(|| exp.as_i64().and_then(|v| u64::try_from(v).ok()))
            .ok_or(StatusCode::UNAUTHORIZED)?;
        if now_secs >= exp_secs {
            return Err(StatusCode::UNAUTHORIZED);
        }
        expires_at = Some(exp_secs);
    }
    if let Some(nbf) = claims.get("nbf") {
        let nbf_secs = nbf
            .as_u64()
            .or_else(|| nbf.as_i64().and_then(|v| u64::try_from(v).ok()))
            .ok_or(StatusCode::UNAUTHORIZED)?;
        if now_secs < nbf_secs {
            return Err(StatusCode::UNAUTHORIZED);
        }
    }

    let email = claims
        .get("email")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned();
    let id = claims
        .get("sub")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| email.clone());
    let name = claims
        .get("name")
        .or_else(|| claims.get("preferred_username"))
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| id.clone());
    if id.is_empty() {
        return Err(denied);
    }
    let roles = extract_jwt_roles(&claims);

    Ok((
        UserInfo {
            authenticated: true,
            id,
            email,
            name,
            roles,
        },
        expires_at,
    ))
}

fn extract_jwt_roles(claims: &serde_json::Map<String, Value>) -> Vec<String> {
    let source = claims
        .get("roles")
        .or_else(|| claims.get("groups"))
        .or_else(|| claims.get("realm_access").and_then(|r| r.get("roles")));
    match source {
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .collect(),
        Some(Value::String(s)) => s
            .split([',', ';', ' '])
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .collect(),
        _ => Vec::new(),
    }
}

