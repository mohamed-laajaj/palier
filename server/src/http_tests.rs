#![cfg(test)]

use super::*;

fn headers(host: &str, origin: Option<&str>) -> HeaderMap {
    let mut map = HeaderMap::new();
    map.insert(header::HOST, host.parse().unwrap());
    if let Some(origin) = origin {
        map.insert(header::ORIGIN, origin.parse().unwrap());
    }
    map
}

fn base64url_encode(data: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut out = String::with_capacity((data.len() * 4).div_ceil(3));
    let mut i = 0;
    while i + 3 <= data.len() {
        let n = ((data[i] as u32) << 16) | ((data[i + 1] as u32) << 8) | (data[i + 2] as u32);
        out.push(TABLE[((n >> 18) & 63) as usize] as char);
        out.push(TABLE[((n >> 12) & 63) as usize] as char);
        out.push(TABLE[((n >> 6) & 63) as usize] as char);
        out.push(TABLE[(n & 63) as usize] as char);
        i += 3;
    }
    match data.len() - i {
        1 => {
            let n = (data[i] as u32) << 16;
            out.push(TABLE[((n >> 18) & 63) as usize] as char);
            out.push(TABLE[((n >> 12) & 63) as usize] as char);
        }
        2 => {
            let n = ((data[i] as u32) << 16) | ((data[i + 1] as u32) << 8);
            out.push(TABLE[((n >> 18) & 63) as usize] as char);
            out.push(TABLE[((n >> 12) & 63) as usize] as char);
            out.push(TABLE[((n >> 6) & 63) as usize] as char);
        }
        _ => {}
    }
    out
}

fn sign_hs256(header_json: &str, payload_json: &str, secret: &[u8]) -> String {
    let h = base64url_encode(header_json.as_bytes());
    let p = base64url_encode(payload_json.as_bytes());
    let input = format!("{h}.{p}");
    let sig = hmac_sha256(secret, input.as_bytes());
    format!("{input}.{}", base64url_encode(&sig))
}

#[test]
fn only_the_same_origin_may_connect() {
    assert!(same_origin(&headers(
        "localhost:8600",
        Some("http://localhost:8600")
    )));
    assert!(same_origin(&headers("localhost:8600", None)));
    assert!(!same_origin(&headers(
        "localhost:8600",
        Some("https://evil.example")
    )));
    assert!(!same_origin(&headers("localhost:8600", Some("null"))));
}

#[test]
fn host_names_are_read_without_their_port() {
    assert_eq!(name_of("localhost:8600"), Some("localhost"));
    assert_eq!(name_of("[::1]:8600"), Some("[::1]"));
    assert_eq!(name_of("evil.example"), Some("evil.example"));
    assert_eq!(name_of("localhost:notaport"), None);
    assert_eq!(name_of("localhost:99999"), None);
}

#[test]
fn filenames_strip_header_injection_characters() {
    assert_eq!(safe_filename("sales_2026.csv"), "sales_2026.csv");
    assert_eq!(safe_filename("../../bad\"\r\nname.txt"), "....badname.txt");
    assert_eq!(safe_filename(""), "download.bin");
}

#[test]
fn header_auth_extracts_user_and_falls_back_to_anonymous() {
    let cfg = ServerConfig {
        auth_mode: AuthMode::Headers,
        ..Default::default()
    };
    let empty = HeaderMap::new();
    let anon = extract_user(&cfg, &empty).unwrap().unwrap();
    assert!(!anon.authenticated);
    assert!(anon.roles.is_empty());

    let mut hdrs = HeaderMap::new();
    hdrs.insert("x-forwarded-user", "u42".parse().unwrap());
    hdrs.insert("x-forwarded-email", "alex@example.org".parse().unwrap());
    hdrs.insert("x-forwarded-preferred-username", "Alex".parse().unwrap());
    hdrs.insert(
        "x-forwarded-groups",
        "admin, analytics; analyst".parse().unwrap(),
    );
    let user = extract_user(&cfg, &hdrs).unwrap().unwrap();
    assert!(user.authenticated);
    assert_eq!(user.id, "u42");
    assert_eq!(user.email, "alex@example.org");
    assert_eq!(user.name, "Alex");
    assert_eq!(user.roles, vec!["admin", "analytics", "analyst"]);
}

#[test]
fn jwt_auth_accepts_valid_hs256_and_rejects_bad_sig_or_expired() {
    let secret = "super-secret-signing-key";
    let cfg = ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some(secret.into()),
        ..Default::default()
    };
    let future_exp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs()
        + 3600;
    let tok = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        &format!(
            r#"{{"sub":"usr-7","email":"alice@example.org","name":"Alice","roles":["finance","viewer"],"exp":{future_exp}}}"#
        ),
        secret.as_bytes(),
    );

    // Bearer header
    let mut hdrs = HeaderMap::new();
    hdrs.insert(
        header::AUTHORIZATION,
        format!("Bearer {tok}").parse().unwrap(),
    );
    let user = extract_user(&cfg, &hdrs).unwrap().unwrap();
    assert!(user.authenticated);
    assert_eq!(user.id, "usr-7");
    assert_eq!(user.email, "alice@example.org");
    assert_eq!(user.name, "Alice");
    assert_eq!(user.roles, vec!["finance", "viewer"]);

    // Cookie fallback
    let mut cookie_hdrs = HeaderMap::new();
    cookie_hdrs.insert(
        header::COOKIE,
        format!("foo=1; palier_token={tok}").parse().unwrap(),
    );
    let cookie_user = extract_user(&cfg, &cookie_hdrs).unwrap().unwrap();
    assert_eq!(cookie_user.id, "usr-7");

    // Bad signature
    let bad_sig = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        &format!(r#"{{"sub":"usr-7","exp":{future_exp}}}"#),
        b"wrong-secret",
    );
    let mut bad_hdrs = HeaderMap::new();
    bad_hdrs.insert(
        header::AUTHORIZATION,
        format!("Bearer {bad_sig}").parse().unwrap(),
    );
    assert_eq!(extract_user(&cfg, &bad_hdrs), Err(StatusCode::UNAUTHORIZED));

    // Expired token
    let expired = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        r#"{"sub":"usr-7","exp":1000}"#,
        secret.as_bytes(),
    );
    let mut exp_hdrs = HeaderMap::new();
    exp_hdrs.insert(
        header::AUTHORIZATION,
        format!("Bearer {expired}").parse().unwrap(),
    );
    assert_eq!(extract_user(&cfg, &exp_hdrs), Err(StatusCode::UNAUTHORIZED));

    // Missing token
    assert_eq!(
        extract_user(&cfg, &HeaderMap::new()),
        Err(StatusCode::UNAUTHORIZED)
    );
}

#[test]
fn table_filter_parses_single_semicolon_repeatable_and_comma_specs() {
    let p1 = parse_table_params(vec![
        ("q".into(), " Paris ".into()),
        ("filter".into(), "0:active;;2:retail".into()),
        ("filter".into(), "3:1,000".into()),
        ("sort".into(), "1".into()),
        ("desc".into(), "true".into()),
    ])
    .unwrap();
    assert_eq!(p1.filter.query.as_deref(), Some("Paris"));
    assert_eq!(
        p1.filter.column_filters,
        vec![
            (0, "active".into()),
            (2, "retail".into()),
            (3, "1,000".into())
        ]
    );
    assert_eq!(
        p1.order,
        Some(Order {
            column: 1,
            descending: true
        })
    );

    let p2 = parse_table_params(vec![("filter".into(), "0:a,1:b".into())]).unwrap();
    assert_eq!(
        p2.filter.column_filters,
        vec![(0, "a".into()), (1, "b".into())]
    );

    assert!(parse_table_params(vec![("filter".into(), "badcol:x".into())]).is_err());
    assert!(parse_table_params(vec![("filter".into(), "nocolon".into())]).is_err());
    assert!(parse_table_params(vec![("filter".into(), "0:ok;;bad".into())]).is_err());
}

#[test]
fn content_disposition_supports_rfc5987_unicode_filenames() {
    assert_eq!(
        content_disposition_attachment("report.csv")
            .to_str()
            .unwrap(),
        r#"attachment; filename="report.csv""#
    );
    let hdr = content_disposition_attachment("résumé 2026.xlsx");
    let hdr_str = hdr.to_str().unwrap();
    assert!(hdr_str.starts_with(r#"attachment; filename=""#));
    assert!(hdr_str.contains("filename*=UTF-8''r%C3%A9sum%C3%A9%202026.xlsx"));
}

fn spawn_test_app(config: ServerConfig) -> (tokio::process::Child, Arc<App>) {
    let mut child = tokio::process::Command::new("sh")
        .args(["-c", "cat >/dev/null"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .expect("spawn sink worker");
    let stdin = child.stdin.take().unwrap();
    (child, Arc::new(App::with_config(vec![stdin], config)))
}

#[tokio::test]
async fn verify_session_owner_enforces_headers_and_jwt_and_allows_none() {
    // AuthMode::None always allows
    let (_c0, app_none) = spawn_test_app(ServerConfig::default());
    let sess_owned = Session::with_owner(Some("alice".into()));
    assert_eq!(
        verify_session_owner(&app_none, &HeaderMap::new(), None, &sess_owned),
        Ok(())
    );

    // AuthMode::Headers: matching owner succeeds, different user or anonymous gets 403
    let (_c1, app_hdr) = spawn_test_app(ServerConfig {
        auth_mode: AuthMode::Headers,
        ..Default::default()
    });
    let mut h_alice = HeaderMap::new();
    h_alice.insert("x-forwarded-user", "alice".parse().unwrap());
    assert_eq!(
        verify_session_owner(&app_hdr, &h_alice, None, &sess_owned),
        Ok(())
    );

    let mut h_bob = HeaderMap::new();
    h_bob.insert("x-forwarded-user", "bob".parse().unwrap());
    assert_eq!(
        verify_session_owner(&app_hdr, &h_bob, None, &sess_owned),
        Err(StatusCode::FORBIDDEN)
    );
    assert_eq!(
        verify_session_owner(&app_hdr, &HeaderMap::new(), None, &sess_owned),
        Err(StatusCode::FORBIDDEN)
    );

    // AuthMode::Jwt: valid matching JWT passes, mismatched JWT -> 403, missing JWT -> 401
    let secret = "unit-test-jwt-secret";
    let (_c2, app_jwt) = spawn_test_app(ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some(secret.into()),
        ..Default::default()
    });
    let exp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs()
        + 3600;
    let tok_alice = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        &format!(r#"{{"sub":"alice","exp":{exp}}}"#),
        secret.as_bytes(),
    );
    let tok_bob = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        &format!(r#"{{"sub":"bob","exp":{exp}}}"#),
        secret.as_bytes(),
    );
    let mut hj_alice = HeaderMap::new();
    hj_alice.insert(
        header::AUTHORIZATION,
        format!("Bearer {tok_alice}").parse().unwrap(),
    );
    assert_eq!(
        verify_session_owner(&app_jwt, &hj_alice, None, &sess_owned),
        Ok(())
    );

    let mut hj_bob = HeaderMap::new();
    hj_bob.insert(
        header::AUTHORIZATION,
        format!("Bearer {tok_bob}").parse().unwrap(),
    );
    assert_eq!(
        verify_session_owner(&app_jwt, &hj_bob, None, &sess_owned),
        Err(StatusCode::FORBIDDEN)
    );
    assert_eq!(
        verify_session_owner(&app_jwt, &HeaderMap::new(), None, &sess_owned),
        Err(StatusCode::UNAUTHORIZED)
    );
}

#[tokio::test]
async fn stream_upload_body_handles_memory_spool_0600_and_cleans_up_on_overflow() {
    let (_c, app) = spawn_test_app(ServerConfig::default());
    let (sid, _, _, _rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let dir = app.upload_dir().to_path_buf();

    // 1. Small upload stays in memory (no temp files written)
    let small = vec![b'a'; 1024];
    let (p_small, reserved_small) = stream_upload_body(
        app.clone(),
        sid.clone(),
        dir.clone(),
        "small1".into(),
        Body::from(small.clone()),
        MAX_UPLOAD,
    )
    .await
    .unwrap();
    assert_eq!(reserved_small, small.len());
    app.release_upload_reservation(&sid, reserved_small);
    match p_small {
        UploadPayload::Memory(v) => assert_eq!(v, small),
        UploadPayload::File { .. } => panic!("small upload must stay in memory"),
    }

    // 2. Large (> 256 KiB) streamed in multiple chunks spills to 0600 file on disk
    let chunk = Bytes::from(vec![b'B'; 100 * 1024]);
    let chunks = vec![
        Ok::<Bytes, io::Error>(chunk.clone()),
        Ok(chunk.clone()),
        Ok(chunk.clone()),
    ];
    let stream_body = Body::from_stream(futures_util::stream::iter(chunks));
    let (p_large, reserved_large) = stream_upload_body(
        app.clone(),
        sid.clone(),
        dir.clone(),
        "large1".into(),
        stream_body,
        MAX_UPLOAD,
    )
    .await
    .unwrap();
    assert_eq!(reserved_large, 300 * 1024);
    app.release_upload_reservation(&sid, reserved_large);
    match p_large {
        UploadPayload::File { path, size } => {
            assert_eq!(size, 300 * 1024);
            assert!(path.exists());
            assert_eq!(std::fs::read(&path).unwrap().len(), 300 * 1024);
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let mode = std::fs::symlink_metadata(&path)
                    .unwrap()
                    .permissions()
                    .mode()
                    & 0o777;
                assert_eq!(mode, 0o600);
            }
            let _ = std::fs::remove_file(&path);
        }
        UploadPayload::Memory(_) => panic!("large upload must spool to disk"),
    }

    // 3. Stream exceeding max_bytes AFTER spilling past 256 KiB cleans up temp file and refunds quota immediately
    let over_chunks = vec![
        Ok::<Bytes, io::Error>(Bytes::from(vec![b'C'; 200 * 1024])),
        Ok(Bytes::from(vec![b'C'; 100 * 1024])), // 300 KiB > 256 KiB -> spills to disk
        Ok(Bytes::from(vec![b'C'; 200 * 1024])), // 500 KiB > 400 KiB limit -> aborts!
    ];
    let over_body = Body::from_stream(futures_util::stream::iter(over_chunks));
    let err = stream_upload_body(
        app.clone(),
        sid.clone(),
        dir.clone(),
        "over1".into(),
        over_body,
        400 * 1024,
    )
    .await
    .err()
    .expect("must reject oversized stream");
    assert!(matches!(err, StreamUploadError::TooLarge));
    assert_eq!(app.metrics()["upload_bytes"], 0);
    assert!(
        !dir.join("over1.tmp").exists(),
        "partial .tmp file must be cleaned up"
    );
    assert!(
        !dir.join("over1.upload").exists(),
        "no .upload file may remain"
    );
}

#[tokio::test]
async fn rate_limit_returns_429_with_retry_after_and_updates_metrics() {
    let (_c, app) = spawn_test_app(ServerConfig {
        rate_limit_rps: 1.0, // burst = max(ceil(2.0), 10) = 10
        ..Default::default()
    });
    let (sid, _, _, _rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let hdrs = headers("localhost:8600", Some("http://localhost:8600"));

    let raw = |text: &str| serde_json::value::RawValue::from_string(text.to_owned()).unwrap();
    app.apply(
        crate::frames::FromWorker::Set {
            sid: app.worker_wire(&sid),
            id: "field".into(),
            parent: "main".into(),
            order: raw("[0]"),
            kind: "upload".into(),
            widget: true,
            props: raw(r#"{"token":"test","disabled":false,"max_bytes":10}"#),
        },
        vec![],
    );
    // First 10 calls consume the burst
    for _ in 0..10 {
        let resp = upload_file(
            State(app.clone()),
            Extension(PeerIp(None)),
            Path(sid.clone()),
            Query(UploadQuery {
                control: "field".into(),
                token: "test".into(),
                name: "a.txt".into(),
                mime: "text/plain".into(),
            }),
            hdrs.clone(),
            Body::from("hi"),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::OK);
    }

    // 11th call is rate-limited with 429 + Retry-After
    let limited = upload_file(
        State(app.clone()),
        Extension(PeerIp(None)),
        Path(sid.clone()),
        Query(UploadQuery {
            control: "field".into(),
            token: "test".into(),
            name: "a.txt".into(),
            mime: "text/plain".into(),
        }),
        hdrs.clone(),
        Body::from("hi"),
    )
    .await;
    assert_eq!(limited.status(), StatusCode::TOO_MANY_REQUESTS);
    let retry_after: u64 = limited
        .headers()
        .get(header::RETRY_AFTER)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.parse().ok())
        .expect("Retry-After header must be present");
    assert!(retry_after >= 1);

    // Exposed in both JSON /metrics and Prometheus format
    assert_eq!(app.metrics()["palier_rate_limited_requests_total"], 1);
    assert!(
        app.metrics_prometheus()
            .contains("palier_rate_limited_requests_total 1")
    );

    // Verify /metrics handler returns JSON by default and Prometheus when Accept: text/plain
    let local = Extension(PeerIp(Some("127.0.0.1".parse().unwrap())));
    let public = Extension(PeerIp(Some("192.0.2.1".parse().unwrap())));
    assert_eq!(
        metrics(
            State(app.clone()),
            HeaderMap::new(),
            Query(HashMap::new()),
            public
        )
        .await
        .status(),
        StatusCode::FORBIDDEN
    );
    let json_resp = metrics(
        State(app.clone()),
        HeaderMap::new(),
        Query(HashMap::new()),
        local,
    )
    .await;
    assert_eq!(json_resp.status(), StatusCode::OK);
    assert!(
        json_resp
            .headers()
            .get(header::CONTENT_TYPE)
            .unwrap()
            .to_str()
            .unwrap()
            .contains("application/json")
    );

    let mut prom_hdrs = HeaderMap::new();
    prom_hdrs.insert(header::ACCEPT, "text/plain; version=0.0.4".parse().unwrap());
    let prom_resp = metrics(State(app.clone()), prom_hdrs, Query(HashMap::new()), local).await;
    assert_eq!(prom_resp.status(), StatusCode::OK);
    assert!(
        prom_resp
            .headers()
            .get(header::CONTENT_TYPE)
            .unwrap()
            .to_str()
            .unwrap()
            .contains("text/plain")
    );
}

#[tokio::test]
async fn session_check_enforces_origin_auth_and_mismatch_header() {
    let (_c, app) = spawn_test_app(ServerConfig {
        auth_mode: AuthMode::Headers,
        proxy_secret: Some("s3cr3t-proxy".into()),
        ..Default::default()
    });
    let alice = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.invalid".into(),
        name: "Alice".into(),
        roles: vec!["manager".into()],
    };
    let (sid, _, _, _rx) = app
        .join(None, HashMap::new(), Some(alice), None)
        .await
        .unwrap();
    let ip = || Extension(PeerIp(Some(IpAddr::from([127, 0, 0, 1]))));

    let mk = |origin: Option<&str>, user: Option<&str>, secret: Option<&str>, s: Option<&str>| {
        let mut h = headers("localhost:8600", origin);
        if let Some(sec) = secret {
            h.insert("x-palier-proxy-secret", sec.parse().unwrap());
        }
        if let Some(u) = user {
            h.insert("x-forwarded-user", u.parse().unwrap());
        }
        if let Some(id) = s {
            h.insert(HEADER_SESSION_ID, id.parse().unwrap());
        }
        h
    };

    let foreign = session_check(
        State(app.clone()),
        ip(),
        mk(
            Some("http://localhost:8600"),
            Some("bob"),
            Some("s3cr3t-proxy"),
            Some(&sid),
        ),
    )
    .await;
    assert_eq!(foreign.status(), StatusCode::FORBIDDEN);
    assert_eq!(
        foreign
            .headers()
            .get(HEADER_SESSION_MISMATCH)
            .and_then(|v| v.to_str().ok()),
        Some("1")
    );
    assert_eq!(
        foreign
            .headers()
            .get(header::CACHE_CONTROL)
            .and_then(|v| v.to_str().ok()),
        Some(CACHE_NO_STORE)
    );

    let anon = session_check(
        State(app.clone()),
        ip(),
        mk(
            Some("http://localhost:8600"),
            None,
            Some("s3cr3t-proxy"),
            Some(&sid),
        ),
    )
    .await;
    assert_eq!(anon.status(), StatusCode::FORBIDDEN);
    assert_eq!(
        anon.headers()
            .get(HEADER_SESSION_MISMATCH)
            .and_then(|v| v.to_str().ok()),
        Some("1")
    );

    let same = session_check(
        State(app.clone()),
        ip(),
        mk(
            Some("http://localhost:8600"),
            Some("alice"),
            Some("s3cr3t-proxy"),
            Some(&sid),
        ),
    )
    .await;
    assert_eq!(same.status(), StatusCode::NO_CONTENT);
    assert!(same.headers().get(HEADER_SESSION_MISMATCH).is_none());
    assert_eq!(
        same.headers()
            .get(header::CACHE_CONTROL)
            .and_then(|v| v.to_str().ok()),
        Some(CACHE_NO_STORE)
    );

    let missing = session_check(
        State(app.clone()),
        ip(),
        mk(
            Some("http://localhost:8600"),
            Some("bob"),
            Some("s3cr3t-proxy"),
            Some("ffffffffffffffffffffffffffffffff"),
        ),
    )
    .await;
    assert_eq!(missing.status(), StatusCode::NO_CONTENT);
    assert!(missing.headers().get(HEADER_SESSION_MISMATCH).is_none());

    let bad_secret = session_check(
        State(app.clone()),
        ip(),
        mk(
            Some("http://localhost:8600"),
            Some("bob"),
            Some("wrong"),
            Some(&sid),
        ),
    )
    .await;
    assert_eq!(bad_secret.status(), StatusCode::FORBIDDEN);
    assert!(bad_secret.headers().get(HEADER_SESSION_MISMATCH).is_none());

    let cross_origin = session_check(
        State(app.clone()),
        ip(),
        mk(
            Some("https://evil.invalid"),
            Some("bob"),
            Some("s3cr3t-proxy"),
            Some(&sid),
        ),
    )
    .await;
    assert_eq!(cross_origin.status(), StatusCode::FORBIDDEN);
    assert!(
        cross_origin
            .headers()
            .get(HEADER_SESSION_MISMATCH)
            .is_none()
    );

    let (_c_none, app_none) = spawn_test_app(ServerConfig::default());
    let open = session_check(
        State(app_none),
        ip(),
        mk(Some("http://localhost:8600"), None, None, Some(&sid)),
    )
    .await;
    assert_eq!(open.status(), StatusCode::NO_CONTENT);
    assert!(open.headers().get(HEADER_SESSION_MISMATCH).is_none());
}

#[tokio::test]
async fn http_handlers_enforce_session_ownership_across_endpoints() {
    let (_c, app) = spawn_test_app(ServerConfig {
        auth_mode: AuthMode::Headers,
        ..Default::default()
    });
    let alice = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.com".into(),
        name: "Alice".into(),
        roles: vec![],
    };
    let (sid, _, _, _rx) = app
        .join(None, HashMap::new(), Some(alice), None)
        .await
        .unwrap();

    let mut bob_hdrs = headers("localhost:8600", Some("http://localhost:8600"));
    bob_hdrs.insert("x-forwarded-user", "bob".parse().unwrap());

    let r_tbl = table_page(
        State(app.clone()),
        Extension(PeerIp(None)),
        Path((sid.clone(), "t1".into())),
        Query(vec![]),
        bob_hdrs.clone(),
    )
    .await;
    assert_eq!(r_tbl.status(), StatusCode::FORBIDDEN);

    let r_exp = table_export(
        State(app.clone()),
        Extension(PeerIp(None)),
        Path((sid.clone(), "t1".into())),
        Query(vec![]),
        bob_hdrs.clone(),
    )
    .await;
    assert_eq!(r_exp.status(), StatusCode::FORBIDDEN);

    let r_asset = session_asset(
        State(app.clone()),
        Extension(PeerIp(None)),
        Path((sid.clone(), "a1".into())),
        bob_hdrs.clone(),
    )
    .await;
    assert_eq!(r_asset.status(), StatusCode::FORBIDDEN);

    let r_up = upload_file(
        State(app.clone()),
        Extension(PeerIp(None)),
        Path(sid.clone()),
        Query(UploadQuery {
            control: "field".into(),
            token: "test".into(),
            name: "x.txt".into(),
            mime: "text/plain".into(),
        }),
        bob_hdrs,
        Body::from("secret"),
    )
    .await;
    assert_eq!(r_up.status(), StatusCode::FORBIDDEN);
}

struct RawHttpResponse {
    status: u16,
    headers: HashMap<String, String>,
    body: Vec<u8>,
}

async fn spawn_http_server(app: Arc<App>) -> (std::net::SocketAddr, tokio::task::JoinHandle<()>) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let handle = tokio::spawn(async move {
        let _ = axum::serve(
            listener,
            router(app).into_make_service_with_connect_info::<SocketAddr>(),
        )
        .await;
    });
    (addr, handle)
}

#[tokio::test]
async fn headers_auth_enforces_trusted_proxies_and_proxy_secret_and_ws_cap() {
    use crate::app::IpNet;
    let cfg = ServerConfig {
        local_only: false,
        auth_mode: AuthMode::Headers,
        trusted_proxies: vec![IpNet::parse("10.0.0.0/8").unwrap()],
        proxy_secret: Some("s3cr3t-proxy".into()),
        ..Default::default()
    };
    let mut hdrs = HeaderMap::new();
    hdrs.insert("x-forwarded-user", "ceo".parse().unwrap());
    // Untrusted peer IP is rejected even with valid secret
    hdrs.insert("x-palier-proxy-secret", "s3cr3t-proxy".parse().unwrap());
    assert_eq!(
        extract_user_with_peer(&cfg, &hdrs, Some("203.0.113.5".parse().unwrap())),
        Err(StatusCode::FORBIDDEN)
    );
    // Trusted peer IP with missing/wrong secret is rejected
    let mut wrong_secret = HeaderMap::new();
    wrong_secret.insert("x-forwarded-user", "ceo".parse().unwrap());
    wrong_secret.insert("x-palier-proxy-secret", "wrong".parse().unwrap());
    assert_eq!(
        extract_user_with_peer(&cfg, &wrong_secret, Some("10.1.2.3".parse().unwrap())),
        Err(StatusCode::FORBIDDEN)
    );
    // Trusted peer IP + matching secret succeeds
    let ok = extract_user_with_peer(&cfg, &hdrs, Some("10.1.2.3".parse().unwrap()))
        .unwrap()
        .unwrap();
    assert_eq!(ok.id, "ceo");

    // Per-session WebSocket fan-out cap rejects the 17th concurrent attach on same sid
    let (_c, app) = spawn_test_app(ServerConfig::default());
    let (sid, _, _, rx0) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let mut holders = vec![rx0];
    for _ in 1..16 {
        let (_, _, _, rx) = app
            .join(Some(sid.clone()), HashMap::new(), None, None)
            .await
            .unwrap();
        holders.push(rx);
    }
    let err = app
        .join(Some(sid.clone()), HashMap::new(), None, None)
        .await
        .unwrap_err();
    assert_eq!(err.kind(), io::ErrorKind::WouldBlock);
    drop(holders);
}

async fn raw_get(
    addr: std::net::SocketAddr,
    path: &str,
    extra_headers: &[(&str, &str)],
) -> RawHttpResponse {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let mut stream = tokio::net::TcpStream::connect(addr).await.unwrap();
    let has_conn = extra_headers
        .iter()
        .any(|(k, _)| k.eq_ignore_ascii_case("connection"));
    let mut req = if has_conn {
        format!("GET {path} HTTP/1.1\r\nHost: localhost:{}\r\n", addr.port())
    } else {
        format!(
            "GET {path} HTTP/1.1\r\nHost: localhost:{}\r\nConnection: close\r\n",
            addr.port()
        )
    };
    for (k, v) in extra_headers {
        let _ = write!(&mut req, "{k}: {v}\r\n");
    }
    req.push_str("\r\n");
    stream.write_all(req.as_bytes()).await.unwrap();
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).await.unwrap();
    let sep = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .expect("valid HTTP response");
    let head = std::str::from_utf8(&raw[..sep]).unwrap();
    let body = raw[sep + 4..].to_vec();
    let mut lines = head.split("\r\n");
    let status_line = lines.next().unwrap();
    let status: u16 = status_line
        .split_whitespace()
        .nth(1)
        .unwrap()
        .parse()
        .unwrap();
    let mut headers = HashMap::new();
    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            headers.insert(k.trim().to_ascii_lowercase(), v.trim().to_owned());
        }
    }
    RawHttpResponse {
        status,
        headers,
        body,
    }
}

#[tokio::test]
async fn readiness_requires_an_initialized_python_worker() {
    let app = Arc::new(App::starting(1, ServerConfig::default()));
    assert_eq!(
        ready(State(app.clone())).await.status(),
        StatusCode::SERVICE_UNAVAILABLE
    );
    let mut child = tokio::process::Command::new("cat")
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .unwrap();
    app.install_worker(0, child.stdin.take().unwrap()).await;
    assert_eq!(ready(State(app.clone())).await.status(), StatusCode::OK);
    app.worker_lost(0);
    assert_eq!(
        ready(State(app.clone())).await.status(),
        StatusCode::SERVICE_UNAVAILABLE
    );
}

#[tokio::test]
async fn ready_returns_200_then_503_on_drain() {
    let (_c, app) = spawn_test_app(ServerConfig::default());
    let (addr, server) = spawn_http_server(app.clone()).await;

    let r1 = raw_get(addr, "/ready", &[]).await;
    assert_eq!(r1.status, 200);
    assert_eq!(r1.body, b"ready");

    let h1 = raw_get(addr, "/health", &[]).await;
    assert_eq!(h1.status, 200);
    assert_eq!(h1.body, b"ok");

    let mut watch = app.shutdown_watch();
    assert!(!*watch.borrow());
    app.begin_drain();
    assert!(app.is_draining());
    watch.changed().await.unwrap();
    assert!(*watch.borrow());

    let r2 = raw_get(addr, "/ready", &[]).await;
    assert_eq!(r2.status, 503);
    assert_eq!(r2.headers.get("retry-after").map(String::as_str), Some("5"));
    assert_eq!(r2.body, b"draining");

    // /health stays 200 as liveness probe while draining.
    let h2 = raw_get(addr, "/health", &[]).await;
    assert_eq!(h2.status, 200);
    assert_eq!(h2.body, b"ok");

    // New WebSocket handshakes are rejected with 503 + Retry-After: 5 while draining.
    let ws_drain = raw_get(
        addr,
        "/ws",
        &[
            ("Connection", "Upgrade, close"),
            ("Upgrade", "websocket"),
            // Fixed 16-byte zero nonce for this synthetic handshake.
            ("Sec-WebSocket-Key", "AAAAAAAAAAAAAAAAAAAAAA=="),
            ("Sec-WebSocket-Version", "13"),
        ],
    )
    .await;
    assert_eq!(ws_drain.status, 503);
    assert_eq!(
        ws_drain.headers.get("retry-after").map(String::as_str),
        Some("5")
    );
    assert_eq!(ws_drain.body, b"draining");

    server.abort();
}

#[tokio::test]
async fn static_assets_support_etag_and_304() {
    let (_c, app) = spawn_test_app(ServerConfig::default());
    let (addr, server) = spawn_http_server(app.clone()).await;

    for retired in [
        "/edit/edit.js",
        "/records.js",
        "/editor.js",
        "/component/a/b.js",
    ] {
        assert_eq!(raw_get(addr, retired, &[]).await.status, 404);
    }

    // 1. /a11y.js served with 200, strong ETag, Vary, Cache-Control, CSP
    let a11y = raw_get(addr, "/a11y.js", &[]).await;
    assert_eq!(a11y.status, 200);
    assert!(!a11y.body.is_empty());
    let etag = a11y.headers.get("etag").expect("ETag present").clone();
    assert!(etag.starts_with('"') && etag.ends_with('"') && etag.len() == 34);
    assert_eq!(
        a11y.headers.get("cache-control").map(String::as_str),
        Some("public, max-age=0, must-revalidate")
    );
    assert_eq!(
        a11y.headers.get("vary").map(String::as_str),
        Some("Accept-Encoding")
    );
    assert!(a11y.headers.contains_key("content-security-policy"));

    // 2. Exact If-None-Match -> 304 Not Modified with empty body + ETag + CSP + Vary
    let not_mod = raw_get(addr, "/a11y.js", &[("If-None-Match", &etag)]).await;
    assert_eq!(not_mod.status, 304);
    assert!(not_mod.body.is_empty());
    assert_eq!(
        not_mod.headers.get("etag").map(String::as_str),
        Some(etag.as_str())
    );
    assert_eq!(
        not_mod.headers.get("vary").map(String::as_str),
        Some("Accept-Encoding")
    );
    assert!(not_mod.headers.contains_key("content-security-policy"));

    // 3. Weak ETag in comma-separated list -> 304 Not Modified
    let weak_list = format!("\"00000000000000000000000000000000\", W/{etag}");
    let not_mod_weak = raw_get(addr, "/a11y.js", &[("If-None-Match", &weak_list)]).await;
    assert_eq!(not_mod_weak.status, 304);
    assert!(not_mod_weak.body.is_empty());

    // 4. Mismatched ETag -> 200 OK with body
    let stale = raw_get(addr, "/a11y.js", &[("If-None-Match", "\"deadbeef\"")]).await;
    assert_eq!(stale.status, 200);
    assert_eq!(stale.body, a11y.body);

    // 5. Font uses immutable Cache-Control and supports 304
    let font_200 = raw_get(addr, "/fonts/geist.woff2", &[]).await;
    assert_eq!(font_200.status, 200);
    assert_eq!(
        font_200.headers.get("cache-control").map(String::as_str),
        Some("public, max-age=31536000, immutable")
    );
    let font_etag = font_200.headers.get("etag").unwrap().clone();
    let font_304 = raw_get(addr, "/fonts/geist.woff2", &[("If-None-Match", &font_etag)]).await;
    assert_eq!(font_304.status, 304);
    assert!(font_304.body.is_empty());

    server.abort();
}

#[tokio::test]
async fn table_arrow_stream_exports_filtered_sorted_morsels_and_enforces_owner_and_rate_limit() {
    use crate::frames::FromWorker;
    use arrow_array::{ArrayRef, Float64Array, RecordBatch, StringArray};
    use arrow_ipc::reader::StreamReader;
    use arrow_ipc::writer::StreamWriter;
    use std::io::Cursor;

    let (_c, app) = spawn_test_app(ServerConfig {
        auth_mode: AuthMode::Headers,
        rate_limit_rps: 1.0, // burst = 10
        ..Default::default()
    });
    let alice = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.com".into(),
        name: "Alice".into(),
        roles: vec![],
    };
    let (sid, _, _, _rx) = app
        .join(None, HashMap::new(), Some(alice), None)
        .await
        .unwrap();

    let batch = RecordBatch::try_from_iter([
        (
            "city",
            Arc::new(StringArray::from(vec![
                Some("Paris"),
                Some("Lyon"),
                Some("Paris Nord"),
                Some("Marseille"),
            ])) as ArrayRef,
        ),
        (
            "revenue",
            Arc::new(Float64Array::from(vec![100.0, 250.0, 400.0, 50.0])) as ArrayRef,
        ),
    ])
    .unwrap();
    let mut ipc = Vec::new();
    {
        let mut writer = StreamWriter::try_new(&mut ipc, &batch.schema()).unwrap();
        writer.write(&batch).unwrap();
        writer.finish().unwrap();
    }
    app.apply(
        FromWorker::Table {
            sid: app.worker_wire(&sid),
            name: "sales".into(),
        },
        ipc,
    );

    assert!(app.table(&sid, "sales").is_none(), "unpublished bytes");
    app.apply(
        FromWorker::Set {
            sid: app.worker_wire(&sid),
            id: "grid".into(),
            parent: String::new(),
            order: serde_json::value::to_raw_value(&[0]).unwrap(),
            kind: "dataframe".into(),
            widget: false,
            props: serde_json::value::RawValue::from_string(r#"{"ref":"sales"}"#.into()).unwrap(),
        },
        vec![],
    );
    let (addr, server) = spawn_http_server(app.clone()).await;
    let path = format!("/table/{sid}/sales/arrow?q=paris&sort=1&desc=true");

    // 1. Different owner -> 403 Forbidden
    let bob = raw_get(addr, &path, &[("x-forwarded-user", "bob")]).await;
    assert_eq!(bob.status, 403);

    // The table must be read with the same identity as the open session.
    let incomplete = raw_get(addr, &path, &[("x-forwarded-user", "alice")]).await;
    assert_eq!(incomplete.status, 403);
    let alice_headers = [
        ("x-forwarded-user", "alice"),
        ("x-forwarded-email", "alice@example.com"),
        ("x-forwarded-name", "Alice"),
    ];
    // 2. Matching owner -> 200 Arrow IPC Stream with filtered+sorted rows and X-Arrow-* headers
    let ok = raw_get(addr, &path, &alice_headers).await;
    assert_eq!(ok.status, 200);
    assert_eq!(
        ok.headers.get("content-type").map(String::as_str),
        Some("application/vnd.apache.arrow.stream")
    );
    assert_eq!(
        ok.headers.get("cache-control").map(String::as_str),
        Some("no-store")
    );
    assert_eq!(
        ok.headers.get("x-arrow-rows").map(String::as_str),
        Some("2")
    );
    assert_eq!(
        ok.headers.get("x-arrow-morsels").map(String::as_str),
        Some("1")
    );

    let reader = StreamReader::try_new(Cursor::new(ok.body), None).unwrap();
    let batches: Vec<RecordBatch> = reader.collect::<Result<_, _>>().unwrap();
    assert_eq!(batches.len(), 1);
    assert_eq!(batches[0].num_rows(), 2);
    let cities = batches[0]
        .column(0)
        .as_any()
        .downcast_ref::<StringArray>()
        .unwrap();
    let revs = batches[0]
        .column(1)
        .as_any()
        .downcast_ref::<Float64Array>()
        .unwrap();
    assert_eq!(cities.value(0), "Paris Nord");
    assert_eq!(cities.value(1), "Paris");
    assert_eq!(revs.value(0), 400.0);
    assert_eq!(revs.value(1), 100.0);

    // 3. Exhaust burst (1 already used + 9 more = 10), then 11th returns 429 Too Many Requests
    for _ in 0..9 {
        let r = raw_get(addr, &path, &alice_headers).await;
        assert_eq!(r.status, 200);
    }
    let limited = raw_get(addr, &path, &alice_headers).await;
    assert_eq!(limited.status, 429);
    assert!(limited.headers.contains_key("retry-after"));

    server.abort();
}

#[tokio::test]
async fn traceparent_and_request_id_propagate_and_serialize_to_worker() {
    use crate::frames::{ToWorker, write as write_frame};

    // 1. Fresh generation yields valid W3C traceparent (00-<32hex>-<16hex>-01)
    let (tid, tp) = extract_or_generate_trace(&HeaderMap::new());
    assert!(is_nonzero_hex(&tid, 32));
    let parts: Vec<&str> = tp.split('-').collect();
    assert_eq!(parts.len(), 4);
    assert_eq!(parts[0], "00");
    assert_eq!(parts[1], tid);
    assert!(is_nonzero_hex(parts[2], 16));
    assert_eq!(parts[3], "01");

    // 2. Incoming valid W3C traceparent preserves trace_id and rotates span_id
    let incoming_tid = "4bf92f3577b34da6a3ce929d0e0e4736";
    let incoming_span = "00f067aa0ba902b7";
    let incoming_tp = format!("00-{incoming_tid}-{incoming_span}-01");
    let mut h_tp = HeaderMap::new();
    h_tp.insert(HEADER_TRACEPARENT, incoming_tp.parse().unwrap());
    let (kept_tid, out_tp) = extract_or_generate_trace(&h_tp);
    assert_eq!(kept_tid, incoming_tid);
    let out_parts: Vec<&str> = out_tp.split('-').collect();
    assert_eq!(out_parts[1], incoming_tid);
    assert!(is_nonzero_hex(out_parts[2], 16));
    assert_ne!(out_parts[2], incoming_span);
    assert_eq!(out_parts[3], "01");

    // 3. HTTP middleware echoes X-Request-Id & traceparent on responses
    let (_c, app) = spawn_test_app(ServerConfig::default());
    let (addr, server) = spawn_http_server(app.clone()).await;

    let r_gen = raw_get(addr, "/health", &[]).await;
    assert_eq!(r_gen.status, 200);
    let resp_req_id = r_gen
        .headers
        .get("x-request-id")
        .expect("X-Request-Id echoed");
    let resp_tp = r_gen
        .headers
        .get("traceparent")
        .expect("traceparent echoed");
    assert!(is_nonzero_hex(resp_req_id, 32));
    assert!(resp_tp.starts_with(&format!("00-{resp_req_id}-")));

    let r_prop = raw_get(addr, "/health", &[("traceparent", &incoming_tp)]).await;
    assert_eq!(r_prop.status, 200);
    assert_eq!(
        r_prop.headers.get("x-request-id").map(String::as_str),
        Some(incoming_tid)
    );
    let prop_tp = r_prop.headers.get("traceparent").unwrap();
    assert!(prop_tp.starts_with(&format!("00-{incoming_tid}-")));

    let r_custom = raw_get(addr, "/health", &[("X-Request-Id", "req-custom.42_ok")]).await;
    assert_eq!(r_custom.status, 200);
    assert_eq!(
        r_custom.headers.get("x-request-id").map(String::as_str),
        Some("req-custom.42_ok")
    );
    let custom_tp = r_custom.headers.get("traceparent").unwrap();
    assert!(parse_w3c_traceparent(custom_tp).is_some());

    server.abort();

    // 4. Serialization of trace_id in ToWorker::Open and ToWorker::Events
    let mut open_buf = Vec::new();
    let query = HashMap::new();
    write_frame(
        &mut open_buf,
        &ToWorker::Open {
            sid: "s1",
            query: &query,
            user: None,
            trace_id: Some(incoming_tid.into()),
        },
    )
    .await
    .unwrap();
    let olen = u32::from_be_bytes(open_buf[0..4].try_into().unwrap()) as usize;
    let open_json: Value = serde_json::from_slice(&open_buf[8..8 + olen]).unwrap();
    assert_eq!(open_json["type"], "open");
    assert_eq!(open_json["trace_id"], incoming_tid);

    let mut ev_buf = Vec::new();
    write_frame(
        &mut ev_buf,
        &ToWorker::Events {
            sid: "s1",
            values: serde_json::json!({"slider": 7}),
            trace_id: Some(incoming_tid.into()),
        },
    )
    .await
    .unwrap();
    let elen = u32::from_be_bytes(ev_buf[0..4].try_into().unwrap()) as usize;
    let ev_json: Value = serde_json::from_slice(&ev_buf[8..8 + elen]).unwrap();
    assert_eq!(ev_json["type"], "events");
    assert_eq!(ev_json["trace_id"], incoming_tid);
    assert_eq!(ev_json["values"]["slider"], 7);
}

#[test]
fn jwt_require_exp_controls_hs256_without_exp_and_enforces_exact_boundary() {
    let secret = "synthetic-hs256-lifetime-test-key";
    let cfg_default = ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some(secret.into()),
        jwt_require_exp: false,
        ..Default::default()
    };
    let cfg_strict = ServerConfig {
        jwt_require_exp: true,
        ..cfg_default.clone()
    };

    let no_exp = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        r#"{"sub":"alice","roles":["viewer"]}"#,
        secret.as_bytes(),
    );
    let (user_no_exp, exp_none) = verify_jwt(&no_exp, &cfg_default, 1_000).unwrap();
    assert_eq!(user_no_exp.id, "alice");
    assert_eq!(exp_none, None);
    assert_eq!(
        verify_jwt(&no_exp, &cfg_strict, 1_000),
        Err(StatusCode::UNAUTHORIZED)
    );

    let with_exp = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        r#"{"sub":"alice","roles":["viewer"],"exp":1002}"#,
        secret.as_bytes(),
    );
    let (user_exp, exp_some) = verify_jwt(&with_exp, &cfg_strict, 1_001).unwrap();
    assert_eq!(user_exp.id, "alice");
    assert_eq!(exp_some, Some(1_002));
    // RFC 7519 §4.1.4: current time must be strictly before exp.
    assert_eq!(
        verify_jwt(&with_exp, &cfg_strict, 1_002),
        Err(StatusCode::UNAUTHORIZED)
    );
    assert_eq!(
        verify_jwt(&with_exp, &cfg_default, 1_002),
        Err(StatusCode::UNAUTHORIZED)
    );

    for malformed in [
        r#"{"sub":"alice","exp":null}"#,
        r#"{"sub":"alice","exp":-5}"#,
        r#"{"sub":"alice","exp":"1002"}"#,
        r#"{"sub":"alice","exp":1002.5}"#,
    ] {
        let tok = sign_hs256(
            r#"{"alg":"HS256","typ":"JWT"}"#,
            malformed,
            secret.as_bytes(),
        );
        assert_eq!(
            verify_jwt(&tok, &cfg_default, 1_000),
            Err(StatusCode::UNAUTHORIZED)
        );
    }
}

#[test]
fn connection_deadline_handles_boundary_and_large_exp_without_overflow() {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or(Duration::ZERO);
    let at_boundary = ConnectionDeadline::from_exp(now.as_secs(), now);
    assert!(at_boundary.is_expired());

    let future = ConnectionDeadline::from_exp(now.as_secs().saturating_add(60), now);
    assert!(!future.is_expired());

    let far_future = ConnectionDeadline::from_exp(u64::MAX, now);
    assert!(!far_future.is_expired());
}

struct TestSink(tokio::sync::mpsc::UnboundedSender<Message>);

impl Sink<Message> for TestSink {
    type Error = ();

    fn poll_ready(
        self: Pin<&mut Self>,
        _cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Result<(), Self::Error>> {
        std::task::Poll::Ready(Ok(()))
    }

    fn start_send(self: Pin<&mut Self>, item: Message) -> Result<(), Self::Error> {
        self.0.send(item).map_err(|_| ())
    }

    fn poll_flush(
        self: Pin<&mut Self>,
        _cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Result<(), Self::Error>> {
        std::task::Poll::Ready(Ok(()))
    }

    fn poll_close(
        self: Pin<&mut Self>,
        _cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Result<(), Self::Error>> {
        std::task::Poll::Ready(Ok(()))
    }
}

struct TestStream(tokio::sync::mpsc::UnboundedReceiver<Result<Message, String>>);

impl Stream for TestStream {
    type Item = Result<Message, String>;

    fn poll_next(
        mut self: Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Option<Self::Item>> {
        self.0.poll_recv(cx)
    }
}

fn spawn_echo_worker(
    config: ServerConfig,
) -> (tokio::process::Child, tokio::process::ChildStdout, Arc<App>) {
    let mut child = tokio::process::Command::new("cat")
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .expect("spawn echo worker");
    let stdin = child.stdin.take().unwrap();
    let stdout = child.stdout.take().unwrap();
    (
        child,
        stdout,
        Arc::new(App::with_config(vec![stdin], config)),
    )
}

async fn read_worker_json(stdout: &mut tokio::process::ChildStdout) -> Value {
    use tokio::io::AsyncReadExt;
    let json_len = stdout.read_u32().await.unwrap() as usize;
    let blob_len = stdout.read_u32().await.unwrap() as usize;
    let mut json = vec![0u8; json_len];
    stdout.read_exact(&mut json).await.unwrap();
    if blob_len > 0 {
        let mut blob = vec![0u8; blob_len];
        stdout.read_exact(&mut blob).await.unwrap();
    }
    serde_json::from_slice(&json).unwrap()
}

#[tokio::test]
async fn serve_io_enforces_per_connection_expiry_blocks_late_events_and_keeps_peer_alive() {
    use crate::frames::FromWorker;

    let (_child, mut worker_out, app) = spawn_echo_worker(ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some("synthetic-serve-io-test-secret-0123456789".into()),
        ..Default::default()
    });
    let alice = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.invalid".into(),
        name: "Alice".into(),
        roles: vec!["editor".into()],
    };
    let bob = UserInfo {
        authenticated: true,
        id: "bob".into(),
        email: "bob@example.invalid".into(),
        name: "Bob".into(),
        roles: vec!["viewer".into()],
    };

    // Connection 1 opens the session; Connection 2 attaches to the same sid.
    let (sid, resumed1, snap1, updates1) = app
        .join(None, HashMap::new(), Some(alice.clone()), None)
        .await
        .unwrap();
    assert!(!resumed1);
    let open_frame =
        tokio::time::timeout(Duration::from_secs(2), read_worker_json(&mut worker_out))
            .await
            .unwrap();
    assert_eq!(open_frame["type"], "open");

    let (sid2, resumed2, snap2, updates2) = app
        .join(Some(sid.clone()), HashMap::new(), Some(alice.clone()), None)
        .await
        .unwrap();
    assert_eq!(sid2, sid);
    assert!(resumed2);
    let resume_frame =
        tokio::time::timeout(Duration::from_secs(2), read_worker_json(&mut worker_out))
            .await
            .unwrap();
    assert_eq!(resume_frame["type"], "resume");

    let (tx1, rx1) = tokio::sync::watch::channel(false);
    let (tx2, rx2) = tokio::sync::watch::channel(false);
    let (out1_tx, mut out1_rx) = tokio::sync::mpsc::unbounded_channel();
    let (in1_tx, in1_rx) = tokio::sync::mpsc::unbounded_channel();
    let (out2_tx, mut out2_rx) = tokio::sync::mpsc::unbounded_channel();
    let (in2_tx, in2_rx) = tokio::sync::mpsc::unbounded_channel();

    let att1 = AttachedSession {
        updates: Some(updates1),
        app: app.clone(),
        sid: sid.clone(),
        cleaned_up: false,
        _conn_permit: None,
    };
    let att2 = AttachedSession {
        updates: Some(updates2),
        app: app.clone(),
        sid: sid.clone(),
        cleaned_up: false,
        _conn_permit: None,
    };

    let task1 = tokio::spawn(serve_io(
        att1,
        resumed1,
        snap1,
        "trace-1".into(),
        ConnectionExpiry::Manual(rx1),
        TestSink(out1_tx),
        TestStream(in1_rx),
    ));
    let task2 = tokio::spawn(serve_io(
        att2,
        resumed2,
        snap2,
        "trace-2".into(),
        ConnectionExpiry::Manual(rx2),
        TestSink(out2_tx),
        TestStream(in2_rx),
    ));

    // Drain initial hello + snapshot on both connections.
    for rx in [&mut out1_rx, &mut out2_rx] {
        let m_hello = tokio::time::timeout(Duration::from_secs(2), rx.recv())
            .await
            .unwrap()
            .unwrap();
        assert!(matches!(m_hello, Message::Text(ref t) if t.contains(r#""op":"hello""#)));
        let m_snap = tokio::time::timeout(Duration::from_secs(2), rx.recv())
            .await
            .unwrap()
            .unwrap();
        assert!(matches!(m_snap, Message::Text(ref t) if t.contains(r#""op":"snapshot""#)));
    }

    // Before expiry: Connection 1 sends an event and both receive session updates.
    in1_tx
        .send(Ok(Message::Text(r#"{"k:note":"before_exp"}"#.into())))
        .unwrap();
    let ev_before = tokio::time::timeout(Duration::from_secs(2), read_worker_json(&mut worker_out))
        .await
        .unwrap();
    assert_eq!(ev_before["type"], "events");
    assert_eq!(ev_before["values"]["k:note"], "before_exp");

    app.apply(
        FromWorker::Toast {
            sid: app.worker_wire(&sid),
            body: "live_update".into(),
            icon: None,
        },
        vec![],
    );
    for rx in [&mut out1_rx, &mut out2_rx] {
        let msg = tokio::time::timeout(Duration::from_secs(2), rx.recv())
            .await
            .unwrap()
            .unwrap();
        assert!(matches!(msg, Message::Text(ref t) if t.contains("live_update")));
    }

    // Expire Connection 1 and queue a late post-expiry command at the same time.
    tx1.send(true).unwrap();
    in1_tx
        .send(Ok(Message::Text(
            r#"{"k:cmd":"post_exp_must_not_run"}"#.into(),
        )))
        .unwrap();
    tokio::time::timeout(Duration::from_secs(2), task1)
        .await
        .unwrap()
        .unwrap();

    let mut c1_closed_code = None;
    let mut c1_closed_reason = String::new();
    while let Some(msg) = out1_rx.recv().await {
        if let Message::Close(Some(frame)) = msg {
            c1_closed_code = Some(frame.code);
            c1_closed_reason = frame.reason.to_string();
        }
    }
    assert_eq!(c1_closed_code, Some(WS_CLOSE_TOKEN_EXPIRED));
    assert_eq!(c1_closed_reason, "token expired");

    // Connection 2 remains live on the same session: receives updates and sends events.
    assert_eq!(app.metrics()["active_sessions"], 1);
    assert_eq!(app.metrics()["detached_sessions"], 0);
    app.apply(
        FromWorker::Toast {
            sid: app.worker_wire(&sid),
            body: "after_c1_exp".into(),
            icon: None,
        },
        vec![],
    );
    let c2_update = tokio::time::timeout(Duration::from_secs(2), out2_rx.recv())
        .await
        .unwrap()
        .unwrap();
    assert!(matches!(c2_update, Message::Text(ref t) if t.contains("after_c1_exp")));

    in2_tx
        .send(Ok(Message::Text(r#"{"k:note":"from_conn2"}"#.into())))
        .unwrap();
    // FIFO proof: the very next frame on worker stdin is from Connection 2, never `post_exp_must_not_run`.
    let ev_next = tokio::time::timeout(Duration::from_secs(2), read_worker_json(&mut worker_out))
        .await
        .unwrap();
    assert_eq!(ev_next["type"], "events");
    assert_eq!(ev_next["values"]["k:note"], "from_conn2");

    // Expire Connection 2: session detaches cleanly, foreign user stays blocked, same user resumes.
    tx2.send(true).unwrap();
    tokio::time::timeout(Duration::from_secs(2), task2)
        .await
        .unwrap()
        .unwrap();
    let mut c2_closed_code = None;
    while let Some(msg) = out2_rx.recv().await {
        if let Message::Close(Some(frame)) = msg {
            c2_closed_code = Some(frame.code);
        }
    }
    assert_eq!(c2_closed_code, Some(WS_CLOSE_TOKEN_EXPIRED));
    assert_eq!(app.metrics()["active_sessions"], 0);
    assert_eq!(app.metrics()["detached_sessions"], 1);
    assert!(app.session_exists(&sid));

    let foreign = app
        .join(Some(sid.clone()), HashMap::new(), Some(bob), None)
        .await
        .unwrap_err();
    assert_eq!(foreign.kind(), io::ErrorKind::PermissionDenied);

    let (renewed_sid, resumed, _, _updates3) = app
        .join(Some(sid.clone()), HashMap::new(), Some(alice), None)
        .await
        .unwrap();
    assert_eq!(renewed_sid, sid);
    assert!(resumed);
}

#[tokio::test]
async fn serve_io_already_expired_closes_without_sending_hello_or_forwarding_events() {
    let (_child, mut worker_out, app) = spawn_echo_worker(ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some("synthetic-already-expired-secret-0123456789".into()),
        ..Default::default()
    });
    let alice = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.invalid".into(),
        name: "Alice".into(),
        roles: vec!["viewer".into()],
    };
    let (sid, resumed, snap, updates) = app
        .join(None, HashMap::new(), Some(alice.clone()), None)
        .await
        .unwrap();
    let open_frame =
        tokio::time::timeout(Duration::from_secs(2), read_worker_json(&mut worker_out))
            .await
            .unwrap();
    assert_eq!(open_frame["type"], "open");

    let (_tx, rx) = tokio::sync::watch::channel(true);
    let (out_tx, mut out_rx) = tokio::sync::mpsc::unbounded_channel();
    let (in_tx, in_rx) = tokio::sync::mpsc::unbounded_channel();
    in_tx
        .send(Ok(Message::Text(r#"{"k:cmd":"must_not_run"}"#.into())))
        .unwrap();

    let att = AttachedSession {
        updates: Some(updates),
        app: app.clone(),
        sid: sid.clone(),
        cleaned_up: false,
        _conn_permit: None,
    };
    serve_io(
        att,
        resumed,
        snap,
        "trace-expired".into(),
        ConnectionExpiry::Manual(rx),
        TestSink(out_tx),
        TestStream(in_rx),
    )
    .await;

    let mut msgs = Vec::new();
    while let Some(msg) = out_rx.recv().await {
        msgs.push(msg);
    }
    assert_eq!(msgs.len(), 1);
    match &msgs[0] {
        Message::Close(Some(frame)) => {
            assert_eq!(frame.code, WS_CLOSE_TOKEN_EXPIRED);
            assert_eq!(&*frame.reason, "token expired");
        }
        other => panic!("expected token expired close frame, got {other:?}"),
    }

    // Open a second fresh session and prove the very next worker frame is its `open`, never `must_not_run`.
    let (_sid2, _, _, _u2) = app
        .join(None, HashMap::new(), Some(alice), None)
        .await
        .unwrap();
    let next_frame =
        tokio::time::timeout(Duration::from_secs(2), read_worker_json(&mut worker_out))
            .await
            .unwrap();
    assert_eq!(next_frame["type"], "open");
}

#[test]
fn same_origin_enforces_http_scheme_and_case_insensitive_host() {
    let check = |origin: &str, host: &str| {
        let mut h = HeaderMap::new();
        h.insert(header::ORIGIN, HeaderValue::from_str(origin).unwrap());
        h.insert(header::HOST, HeaderValue::from_str(host).unwrap());
        same_origin(&h)
    };
    assert!(check("https://Example.COM:8443", "example.com:8443"));
    assert!(check("http://LOCALHOST:8600", "localhost:8600"));
    assert!(!check("javascript://example.com", "example.com"));
    assert!(!check("https://example.com:99999", "example.com:99999"));
    assert!(!check("https://evil.example", "example.com"));
}

#[tokio::test]
async fn rate_limit_key_walks_xff_right_to_left_skipping_trusted_proxies() {
    let (_child, _out, app) = spawn_echo_worker(ServerConfig {
        local_only: false,
        trusted_proxies: vec![crate::app::IpNet::parse("10.0.0.0/8").unwrap()],
        proxy_secret: Some("proxy-secret-val".into()),
        ..Default::default()
    });
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-forwarded-for",
        HeaderValue::from_static("1.2.3.4, 203.0.113.9, 10.0.0.5"),
    );
    headers.insert(
        "x-palier-proxy-secret",
        HeaderValue::from_static("proxy-secret-val"),
    );
    let key = rate_limit_key(&app, &headers, Some("10.0.0.1".parse().unwrap()), "sid1");
    assert_eq!(key, "ip:203.0.113.9");
}

#[test]
fn jwt_leeway_accepts_within_window_and_rejects_beyond() {
    let secret = "synthetic-leeway-test-secret-0123456789abcdef";
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs();
    let cfg = ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some(secret.into()),
        jwt_require_exp: true,
        jwt_leeway_s: 30,
        ..Default::default()
    };
    let within = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        &serde_json::json!({"sub": "alice", "exp": now - 10, "nbf": now + 10}).to_string(),
        secret.as_bytes(),
    );
    let mut h = HeaderMap::new();
    h.insert(
        header::AUTHORIZATION,
        HeaderValue::from_str(&format!("Bearer {within}")).unwrap(),
    );
    assert!(extract_user(&cfg, &h).is_ok());

    let beyond = sign_hs256(
        r#"{"alg":"HS256","typ":"JWT"}"#,
        &serde_json::json!({"sub": "alice", "exp": now - 40}).to_string(),
        secret.as_bytes(),
    );
    let mut h2 = HeaderMap::new();
    h2.insert(
        header::AUTHORIZATION,
        HeaderValue::from_str(&format!("Bearer {beyond}")).unwrap(),
    );
    assert!(extract_user(&cfg, &h2).is_err());
}

#[tokio::test]
async fn metrics_rejects_cdn_and_forwarded_proxy_headers_on_loopback() {
    let (_child, _out, app) = spawn_echo_worker(ServerConfig::default());
    for bad_hdr in [
        "cf-connecting-ip",
        "true-client-ip",
        "x-forwarded-host",
        "x-forwarded-proto",
    ] {
        let mut headers = HeaderMap::new();
        headers.insert(
            HeaderName::from_bytes(bad_hdr.as_bytes()).unwrap(),
            HeaderValue::from_static("1.2.3.4"),
        );
        let resp = metrics(
            State(app.clone()),
            headers,
            Query(HashMap::new()),
            Extension(PeerIp(Some("127.0.0.1".parse().unwrap()))),
        )
        .await;
        assert_eq!(resp.status(), StatusCode::FORBIDDEN, "header={bad_hdr}");
    }
}
