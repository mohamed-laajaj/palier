#![cfg(test)]

use super::*;
use arrow_array::{ArrayRef, Float64Array, RecordBatch};
use arrow_ipc::writer::StreamWriter;
use std::process::Stdio;
use tokio::process::{Child, Command};

fn spawn_sink_workers(n: usize) -> (Vec<Child>, Vec<ChildStdin>) {
    let mut children = Vec::with_capacity(n);
    let mut stdins = Vec::with_capacity(n);
    for _ in 0..n {
        let mut child = Command::new("sh")
            .args(["-c", "cat >/dev/null"])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .expect("spawn sink worker");
        stdins.push(child.stdin.take().unwrap());
        children.push(child);
    }
    (children, stdins)
}

#[test]
fn global_cas_shares_one_table_arc_across_sessions() {
    let mut table_cas: HashMap<String, Weak<Table>> = HashMap::new();
    let batch = RecordBatch::try_from_iter([(
        "v",
        Arc::new(Float64Array::from(vec![3.0, 1.0, 2.0])) as ArrayRef,
    )])
    .unwrap();
    let mut bytes = Vec::new();
    let mut writer = StreamWriter::try_new(&mut bytes, &batch.schema()).unwrap();
    writer.write(&batch).unwrap();
    writer.finish().unwrap();
    drop(writer);

    let t1 = Arc::new(Table::from_ipc(bytes.clone()).unwrap());
    table_cas.insert("ref1".into(), Arc::downgrade(&t1));
    let t2 = table_cas.get("ref1").and_then(Weak::upgrade).unwrap();
    assert!(Arc::ptr_eq(&t1, &t2));
    drop(t1);
    drop(t2);
    assert!(table_cas.get("ref1").and_then(Weak::upgrade).is_none());
}

#[tokio::test]
async fn losing_one_worker_detaches_only_its_sessions_and_preserves_its_peer() {
    let (_children, stdins) = spawn_sink_workers(2);
    let app = Arc::new(App::with_config(stdins, ServerConfig::default()));
    let (sid_a, _, _, mut rx_a) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let (sid_b, _, _, _rx_b) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let failed = app.worker_for(&sid_a);
    let survivor = app.worker_for(&sid_b);
    assert_ne!(failed, survivor);
    app.worker_lost(failed);
    assert!(rx_a.recv().await.is_err());
    assert!(!app.session_exists(&sid_a));
    assert!(app.session_exists(&sid_b));
    assert_eq!(app.ready_workers(), 1);
    for _ in 0..3 {
        let (sid, _, _, _rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
        assert_eq!(app.worker_for(&sid), survivor);
    }
    assert_eq!(app.metrics()["worker_loads"][failed], 0);
    assert_eq!(app.metrics()["worker_loads"][survivor], 4);
}

#[tokio::test]
async fn shutdown_refuses_late_events_and_needs_each_session_fence() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = Arc::new(App::with_config(stdins, ServerConfig::default()));
    let (first, _, _, _rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let (second, _, _, _ry) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let first = app.worker_wire(&first);
    let second = app.worker_wire(&second);
    let mut pending = app.pending_drains.subscribe();
    app.begin_drain();
    let reply = async {
        pending.wait_for(|s| s.len() == 2).await.unwrap();
        let event = ToWorker::Events {
            sid: &first,
            values: json!({}),
            trace_id: None,
        };
        assert_eq!(
            app.tell(0, &event).await.unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        for _ in 0..2 {
            app.apply(FromWorker::Drained { sid: first.clone() }, vec![]);
        }
        assert!(pending.borrow().contains(&second));
        app.apply(FromWorker::Drained { sid: second }, vec![]);
    };
    tokio::time::timeout(Duration::from_secs(2), async {
        tokio::join!(app.drain_commands(), reply);
    })
    .await
    .unwrap();
    assert!(app.pending_drains.borrow().is_empty());
}

#[tokio::test]
async fn only_confirmed_cancellations_increment_the_counter() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = Arc::new(App::with_config(stdins, ServerConfig::default()));
    let (sid, _, _, rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    drop(rx);
    app.leave(&sid);
    app.cancel_if_detached(&sid).await;
    assert_eq!(app.metrics()["cancel_requests"], 0);
    app.apply(
        FromWorker::Run {
            sid: app.worker_wire(&sid),
            rest: json!({"busy":true}).as_object().unwrap().clone(),
        },
        vec![],
    );
    app.cancel_if_detached(&sid).await;
    assert_eq!(app.metrics()["cancel_requests"], 1);
    assert_eq!(app.metrics()["cancelled_runs"], 0);
    app.apply(
        FromWorker::Run {
            sid: app.worker_wire(&sid),
            rest: json!({"busy":false,"cancelled":true})
                .as_object()
                .unwrap()
                .clone(),
        },
        vec![],
    );
    assert_eq!(app.metrics()["cancelled_runs"], 1);
    assert!(
        app.metrics_prometheus()
            .contains("palier_cancelled_runs_total 1")
    );
}

#[tokio::test]
async fn each_app_error_moves_the_counter_by_one_in_both_formats() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = Arc::new(App::with_config(stdins, ServerConfig::default()));
    assert_eq!(app.metrics()["app_errors"], 0);
    assert!(
        app.metrics_prometheus()
            .contains("palier_app_errors_total 0\n")
    );
    let mut output = Vec::new();
    for reference in ["E-0A1B2C3D", "E-0A1B2C3D", "E-FFFFFFFF"] {
        let json = json!({"op":"app_error","sid":"s","reference":reference,"line":"ValueError at app.py:7"}).to_string();
        output.extend((json.len() as u32).to_be_bytes());
        output.extend(0u32.to_be_bytes());
        output.extend(json.as_bytes());
    }
    app.follow_worker(0, output.as_slice()).await.unwrap();
    assert_eq!(app.metrics()["app_errors"], 3);
    assert!(
        app.metrics_prometheus()
            .contains("palier_app_errors_total 3\n")
    );
}

#[tokio::test]
async fn bounded_sessions_evict_detached_and_refuse_when_all_attached() {
    let (_children, stdins) = spawn_sink_workers(2);
    let app = App::with_config(
        stdins,
        ServerConfig {
            max_sessions: 2,
            ..Default::default()
        },
    );

    let (sid1, resumed1, _, rx1) = app.join(None, HashMap::new(), None, None).await.unwrap();
    assert!(!resumed1);
    let (sid2, _, _, _rx2) = app.join(None, HashMap::new(), None, None).await.unwrap();

    // Both attached -> third session fails with WouldBlock (HTTP 503).
    let err = app
        .join(None, HashMap::new(), None, None)
        .await
        .unwrap_err();
    assert_eq!(err.kind(), io::ErrorKind::WouldBlock);

    // Detach sid1 -> third session evicts sid1 and succeeds.
    drop(rx1);
    app.leave(&sid1);
    let (sid3, _, _, _rx3) = app.join(None, HashMap::new(), None, None).await.unwrap();
    assert!(app.snapshot(&sid1).is_none());
    assert!(app.snapshot(&sid2).is_some());
    assert!(app.snapshot(&sid3).is_some());

    let m = app.metrics();
    assert_eq!(m["active_sessions"], 2);
    assert_eq!(m["detached_sessions"], 0);
    assert_eq!(m["max_sessions"], 2);
    assert_eq!(m["workers"], 2);
    assert_eq!(
        m["worker_loads"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_u64().unwrap())
            .sum::<u64>(),
        2
    );
}

#[tokio::test]
async fn large_upload_spools_to_disk_and_cleans_up_on_sweep() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(
        stdins,
        ServerConfig {
            session_ttl: Duration::ZERO,
            ..Default::default()
        },
    );
    let (sid, _, _, rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let big = vec![b'A'; DISK_UPLOAD_THRESHOLD + 64];
    let res = app
        .upload(&sid, "big.csv".into(), "text/csv".into(), big)
        .await
        .unwrap();
    let id = match res {
        UploadResult::Ok(id) => id,
        _ => panic!("expected upload ok"),
    };
    let spooled_path = app.upload_dir.join(format!("{id}.upload"));
    assert!(spooled_path.exists());

    drop(rx);
    app.leave(&sid);
    tokio::time::sleep(Duration::from_millis(5)).await;
    app.sweep().await;
    assert!(!spooled_path.exists());
}

#[tokio::test]
async fn upload_dir_has_nonce_0700_permissions_and_cleans_up_on_drop() {
    let (_children, stdins) = spawn_sink_workers(1);
    let dir_path = {
        let app = Arc::new(App::with_config(stdins, ServerConfig::default()));
        let dir = app.upload_dir().to_path_buf();
        assert!(dir.exists());
        let fname = dir.file_name().unwrap().to_str().unwrap();
        let prefix = format!("palier-uploads-{}-", std::process::id());
        assert!(fname.starts_with(&prefix), "unexpected dir name: {fname}");
        let nonce = &fname[prefix.len()..];
        assert_eq!(nonce.len(), 32);
        assert!(nonce.bytes().all(|b| b.is_ascii_hexdigit()));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::symlink_metadata(&dir)
                .unwrap()
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o700);
        }
        dir
    };
    assert!(!dir_path.exists(), "upload_dir must be removed on App drop");
}

#[cfg(unix)]
#[tokio::test]
async fn open_secure_temp_file_enforces_0600_and_refuses_symlinks() {
    use std::os::unix::fs::{PermissionsExt, symlink};

    let (_children, stdins) = spawn_sink_workers(1);
    let app = Arc::new(App::with_config(stdins, ServerConfig::default()));
    let dir = app.upload_dir();

    let good_path = dir.join("safe.tmp");
    let file = open_secure_temp_file(dir, &good_path).unwrap();
    let mode = file.metadata().unwrap().permissions().mode() & 0o777;
    assert_eq!(mode, 0o600);
    drop(file);

    // Pre-existing symlink at target path must fail atomically.
    let link_path = dir.join("evil.tmp");
    symlink("/etc/hosts", &link_path).unwrap();
    assert!(open_secure_temp_file(dir, &link_path).is_err());
}

#[tokio::test]
async fn upload_freed_with_file_id_immediately_deletes_spooled_file() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = Arc::new(App::with_config(stdins, ServerConfig::default()));
    let (sid, _, _, _rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let size = DISK_UPLOAD_THRESHOLD + 128;
    let big = vec![b'Z'; size];
    let id = match app
        .upload(&sid, "data.csv".into(), "text/csv".into(), big)
        .await
        .unwrap()
    {
        UploadResult::Ok(id) => id,
        _ => panic!("expected upload ok"),
    };
    let spooled_path = app.upload_dir().join(format!("{id}.upload"));
    assert!(spooled_path.exists());
    assert_eq!(app.metrics()["upload_bytes"], size as u64);

    app.apply(
        FromWorker::UploadFreed {
            sid: app.worker_wire(&sid),
            bytes: size,
            file_id: Some(id),
            file_ids: Vec::new(),
        },
        Vec::new(),
    );
    assert!(
        !spooled_path.exists(),
        "file must be deleted immediately on UploadFreed"
    );
    assert_eq!(app.metrics()["upload_bytes"], 0);
}

#[tokio::test]
async fn join_records_owner_and_blocks_cross_user_resume() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(
        stdins,
        ServerConfig {
            auth_mode: AuthMode::Headers,
            ..Default::default()
        },
    );
    let alice = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.com".into(),
        name: "Alice".into(),
        roles: vec![],
    };
    let bob = UserInfo {
        authenticated: true,
        id: "bob".into(),
        email: "bob@example.com".into(),
        name: "Bob".into(),
        roles: vec![],
    };
    let (sid, _, _, _rx) = app
        .join(None, HashMap::new(), Some(alice.clone()), None)
        .await
        .unwrap();
    assert_eq!(
        app.with_session(&sid, |s| s.owner_user_id.clone())
            .flatten()
            .as_deref(),
        Some("alice")
    );

    // Bob cannot resume Alice's session
    let err = app
        .join(Some(sid.clone()), HashMap::new(), Some(bob), None)
        .await
        .unwrap_err();
    assert_eq!(err.kind(), io::ErrorKind::PermissionDenied);

    // Same user ID, different role: the previous screen is not applicable.
    let changed = UserInfo {
        roles: vec!["reader".into()],
        ..alice.clone()
    };
    let (fresh_sid, resumed, _, _rx3) = app
        .join(Some(sid.clone()), HashMap::new(), Some(changed), None)
        .await
        .unwrap();
    assert_ne!(fresh_sid, sid);
    assert!(!resumed);

    // Alice can resume her own session
    let (resumed_sid, resumed, _, _rx2) = app
        .join(Some(sid.clone()), HashMap::new(), Some(alice), None)
        .await
        .unwrap();
    assert_eq!(resumed_sid, sid);
    assert!(resumed);
}

#[test]
fn replay_context_frames_mode_scope_identity_and_sorted_roles() {
    let jwt_app = App::starting(
        1,
        ServerConfig {
            auth_mode: AuthMode::Jwt,
            jwt_secret: Some("synthetic-key-1".repeat(3)),
            jwt_issuer: Some("issuer-a".into()),
            jwt_audience: Some("aud-a".into()),
            base_path: "/app".into(),
            ..Default::default()
        },
    );
    let alice_a = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.invalid".into(),
        name: "Alice".into(),
        roles: vec!["viewer".into(), "manager".into(), "viewer".into()],
    };
    let alice_b = UserInfo {
        roles: vec!["manager".into(), "viewer".into()],
        ..alice_a.clone()
    };
    let alice_viewer = UserInfo {
        roles: vec!["viewer".into()],
        ..alice_a.clone()
    };
    let c1 = jwt_app.replay_context(Some(&alice_a)).unwrap();
    let c2 = jwt_app.replay_context(Some(&alice_b)).unwrap();
    let c3 = jwt_app.replay_context(Some(&alice_viewer)).unwrap();
    assert_eq!(c1.len(), 64);
    assert!(
        c1.bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    );
    assert!(!c1.contains("alice") && !c1.contains("manager") && !c1.contains("viewer"));
    assert_eq!(c1, c2);
    assert_ne!(c1, c3);

    // Unambiguous length-prefixed framing prevents boundary collisions.
    let comma = UserInfo {
        roles: vec!["a,b".into()],
        ..alice_a.clone()
    };
    let split = UserInfo {
        roles: vec!["a".into(), "b".into()],
        ..alice_a.clone()
    };
    assert_ne!(
        jwt_app.replay_context(Some(&comma)),
        jwt_app.replay_context(Some(&split))
    );

    let left = UserInfo {
        id: "a".into(),
        roles: vec!["bc".into()],
        ..alice_a.clone()
    };
    let right = UserInfo {
        id: "ab".into(),
        roles: vec!["c".into()],
        ..alice_a.clone()
    };
    assert_ne!(
        jwt_app.replay_context(Some(&left)),
        jwt_app.replay_context(Some(&right))
    );

    // Fail closed when identity is absent or unauthenticated in auth modes.
    let anon = UserInfo::default();
    let empty_id = UserInfo {
        authenticated: true,
        id: String::new(),
        ..UserInfo::default()
    };
    assert!(jwt_app.replay_context(None).is_none());
    assert!(jwt_app.replay_context(Some(&anon)).is_none());
    assert!(jwt_app.replay_context(Some(&empty_id)).is_none());

    // Distinct effective mode / issuer / base_path produce distinct tags.
    let issuer_empty = App::starting(
        1,
        ServerConfig {
            auth_mode: AuthMode::Jwt,
            jwt_secret: Some("synthetic-key-1".repeat(3)),
            jwt_issuer: Some(String::new()),
            jwt_audience: Some("aud-a".into()),
            base_path: "/app".into(),
            ..Default::default()
        },
    );
    let issuer_none = App::starting(
        1,
        ServerConfig {
            auth_mode: AuthMode::Jwt,
            jwt_secret: Some("synthetic-key-1".repeat(3)),
            jwt_issuer: None,
            jwt_audience: Some("aud-a".into()),
            base_path: "/app".into(),
            ..Default::default()
        },
    );
    assert_ne!(
        issuer_empty.replay_context(Some(&alice_a)),
        issuer_none.replay_context(Some(&alice_a))
    );
}

#[test]
fn replay_context_restart_continuity_and_ephemeral_fallback() {
    let alice = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.invalid".into(),
        name: "Alice".into(),
        roles: vec!["analyst".into()],
    };
    let make_app = |cfg| App::starting(1, cfg);
    // HS256 with same configured secret stays stable across restarts; rotation invalidates.
    let hs_a = make_app(ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some("s1".repeat(16)),
        ..Default::default()
    });
    let hs_b = make_app(ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some("s1".repeat(16)),
        ..Default::default()
    });
    let hs_rot = make_app(ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwt_secret: Some("s2".repeat(16)),
        ..Default::default()
    });
    assert_eq!(
        hs_a.replay_context(Some(&alice)),
        hs_b.replay_context(Some(&alice))
    );
    assert_ne!(
        hs_a.replay_context(Some(&alice)),
        hs_rot.replay_context(Some(&alice))
    );

    // Headers with proxy_secret stays stable across restarts; without secret it rotates.
    let hd_s1 = make_app(ServerConfig {
        auth_mode: AuthMode::Headers,
        proxy_secret: Some("p1".repeat(16)),
        ..Default::default()
    });
    let hd_s2 = make_app(ServerConfig {
        auth_mode: AuthMode::Headers,
        proxy_secret: Some("p1".repeat(16)),
        ..Default::default()
    });
    let hd_e1 = make_app(ServerConfig {
        auth_mode: AuthMode::Headers,
        ..Default::default()
    });
    let hd_e2 = make_app(ServerConfig {
        auth_mode: AuthMode::Headers,
        ..Default::default()
    });
    assert_eq!(
        hd_s1.replay_context(Some(&alice)),
        hd_s2.replay_context(Some(&alice))
    );
    assert_ne!(
        hd_s1.replay_context(Some(&alice)),
        hs_a.replay_context(Some(&alice))
    );
    assert_ne!(
        hd_e1.replay_context(Some(&alice)),
        hd_e2.replay_context(Some(&alice))
    );

    for mode in [AuthMode::Headers, AuthMode::Jwt] {
        let start = || {
            make_app(ServerConfig {
                auth_mode: mode,
                jwt_secret: Some("j".repeat(31)),
                proxy_secret: Some("p".repeat(31)),
                ..Default::default()
            })
        };
        let app = start();
        let marker = app.replay_context(Some(&alice));
        assert_eq!(marker, app.replay_context(Some(&alice)));
        assert_ne!(marker, start().replay_context(Some(&alice)));
    }

    // RS256 never derives from public JWKS: each process gets a fresh ephemeral key.
    let jwks = Some(json!({"keys": [{"kty": "RSA", "kid": "k1"}]}));
    let rs_1 = make_app(ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwks: jwks.clone(),
        ..Default::default()
    });
    let rs_2 = make_app(ServerConfig {
        auth_mode: AuthMode::Jwt,
        jwks,
        ..Default::default()
    });
    assert_ne!(
        rs_1.replay_context(Some(&alice)),
        rs_2.replay_context(Some(&alice))
    );

    // Local anonymous remains stable across restarts; non-loopback anonymous rotates.
    let an_l1 = make_app(ServerConfig {
        local_only: true,
        ..Default::default()
    });
    let an_l2 = make_app(ServerConfig {
        local_only: true,
        ..Default::default()
    });
    let an_r1 = make_app(ServerConfig {
        local_only: false,
        ..Default::default()
    });
    let an_r2 = make_app(ServerConfig {
        local_only: false,
        ..Default::default()
    });
    assert_eq!(an_l1.replay_context(None), an_l2.replay_context(None));
    assert_ne!(
        an_l1.replay_context(None),
        hs_a.replay_context(Some(&alice))
    );
    assert_ne!(an_r1.replay_context(None), an_r2.replay_context(None));
}

#[tokio::test]
async fn join_records_replay_context_and_changes_on_role_switch() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(
        stdins,
        ServerConfig {
            auth_mode: AuthMode::Headers,
            proxy_secret: Some("synthetic-proxy".into()),
            ..Default::default()
        },
    );
    let manager = UserInfo {
        authenticated: true,
        id: "alice".into(),
        email: "alice@example.invalid".into(),
        name: "Alice".into(),
        roles: vec!["manager".into()],
    };
    let viewer = UserInfo {
        roles: vec!["viewer".into()],
        ..manager.clone()
    };
    let (sid1, _, _, _rx1) = app
        .join(None, HashMap::new(), Some(manager), None)
        .await
        .unwrap();
    let (sid2, resumed, _, _rx2) = app
        .join(Some(sid1.clone()), HashMap::new(), Some(viewer), None)
        .await
        .unwrap();
    assert!(!resumed);
    assert_ne!(sid1, sid2);
    let c1 = app
        .with_session(&sid1, |s| s.opened.replay_context.clone())
        .flatten();
    let c2 = app
        .with_session(&sid2, |s| s.opened.replay_context.clone())
        .flatten();
    assert!(c1.is_some() && c2.is_some());
    assert_ne!(c1, c2);
}

#[test]
fn ip_net_normalizes_ipv4_mapped_ipv6() {
    let net = IpNet::parse("10.0.0.0/8").unwrap();
    let mapped: IpAddr = "::ffff:10.1.2.3".parse().unwrap();
    let outside: IpAddr = "::ffff:192.168.1.1".parse().unwrap();
    assert!(net.contains(mapped));
    assert!(!net.contains(outside));
}

#[tokio::test]
async fn max_sessions_per_ip_and_anonymous_resume_blocked_in_auth_mode() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(
        stdins,
        ServerConfig {
            auth_mode: AuthMode::Headers,
            proxy_secret: Some("synthetic-proxy".into()),
            max_sessions_per_ip: 1,
            ..Default::default()
        },
    );
    let peer = Some("198.51.100.10".parse().unwrap());
    let (sid1, _, _, _rx1) = app
        .join_with_peer(None, HashMap::new(), None, None, peer)
        .await
        .unwrap();
    // Anonymous resume in authenticated mode must NOT resume sid1 (starts fresh or rejected by per-IP cap).
    let second = app
        .join_with_peer(Some(sid1.clone()), HashMap::new(), None, None, peer)
        .await;
    assert!(second.is_err());

    // From a different IP, anonymous sid1 resume still creates a brand-new sid (resumed=false).
    let peer2 = Some("198.51.100.11".parse().unwrap());
    let (sid2, resumed, _, _rx2) = app
        .join_with_peer(Some(sid1.clone()), HashMap::new(), None, None, peer2)
        .await
        .unwrap();
    assert!(!resumed);
    assert_ne!(sid1, sid2);
}

#[tokio::test]
async fn hibernation_releases_tables_and_restores_on_rejoin() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(
        stdins,
        ServerConfig {
            detach_live: Duration::from_millis(50),
            session_ttl: Duration::from_secs(60),
            ..Default::default()
        },
    );
    let (sid, _, _, rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let batch = RecordBatch::try_from_iter([(
        "v",
        Arc::new(Float64Array::from(vec![1.0, 2.0, 3.0])) as ArrayRef,
    )])
    .unwrap();
    let mut bytes = Vec::new();
    let mut writer = StreamWriter::try_new(&mut bytes, &batch.schema()).unwrap();
    writer.write(&batch).unwrap();
    writer.finish().unwrap();
    drop(writer);
    app.apply(
        FromWorker::Table {
            sid: app.worker_wire(&sid),
            name: "t-hib".into(),
        },
        bytes,
    );
    native_run(
        &app,
        &app.worker_wire(&sid),
        json!({"busy":true, "native":{"revision":0}}),
    );
    app.apply(
        FromWorker::Checkpoint {
            sid: app.worker_wire(&sid),
            state: Some(serde_json::value::RawValue::from_string(r#"{"n":42}"#.into()).unwrap()),
        },
        Vec::new(),
    );
    native_run(
        &app,
        &app.worker_wire(&sid),
        json!({"busy":false, "native":{"revision":1,"checkpoint_revision":1,"effects":[]}}),
    );
    assert_eq!(app.metrics()["table_cas_entries"], 1);
    drop(rx);
    app.leave(&sid);
    tokio::time::sleep(Duration::from_millis(80)).await;
    app.sweep().await;
    let m = app.metrics();
    assert_eq!(m["hibernated_sessions"], 1);
    assert_eq!(m["table_cas_entries"], 0);
    assert_eq!(m["worker_loads"], json!([0]));
    assert!(m["checkpoint_bytes"].as_u64().unwrap() > 0);
    assert!(app.session_exists(&sid));

    // Rejoining re-assigns a worker and transitions out of hibernation cleanly.
    let (sid2, resumed, _, _rx2) = app
        .join(Some(sid.clone()), HashMap::new(), None, None)
        .await
        .unwrap();
    assert_eq!(sid2, sid);
    assert!(resumed);
    assert_eq!(app.metrics()["hibernated_sessions"], 0);
    assert_eq!(app.metrics()["worker_loads"], json!([1]));
}

fn native_run(app: &App, sid: &str, run: Value) {
    app.apply(
        FromWorker::Run {
            sid: sid.to_owned(),
            rest: run.as_object().unwrap().clone(),
        },
        vec![],
    );
}

/// Two browsers arrive together while the worker pipe is in use.
/// These are real join futures; the test only controls their interleaving.
#[tokio::test]
async fn double_rejoin_owns_one_slot() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(
        stdins,
        ServerConfig {
            detach_live: Duration::from_millis(1),
            session_ttl: Duration::from_secs(60),
            ..Default::default()
        },
    );
    let (sid, _, _, rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    native_run(
        &app,
        &app.worker_wire(&sid),
        json!({"busy":true, "native":{"revision":0}}),
    );
    app.apply(
        FromWorker::Checkpoint {
            sid: app.worker_wire(&sid),
            state: Some(serde_json::value::RawValue::from_string("{}".into()).unwrap()),
        },
        Vec::new(),
    );
    native_run(
        &app,
        &app.worker_wire(&sid),
        json!({"busy":false, "native":{"revision":1,"checkpoint_revision":1,"effects":[]}}),
    );
    drop(rx);
    app.leave(&sid);
    tokio::time::sleep(Duration::from_millis(5)).await;
    app.sweep().await;
    assert_eq!(app.metrics()["hibernated_sessions"], 1);
    assert_eq!(app.metrics()["worker_loads"], json!([0]));
    let pipe = app.workers[0].lock().await;
    let mut first = Box::pin(app.join(Some(sid.clone()), HashMap::new(), None, None));
    let mut second = Box::pin(app.join(Some(sid.clone()), HashMap::new(), None, None));
    tokio::select! {
        biased;
        _ = &mut first => panic!("restore bypassed the pipe"),
        _ = tokio::task::yield_now() => {}
    }
    let early = tokio::select! {
        biased;
        second_result = &mut second => Some(second_result),
        _ = tokio::task::yield_now() => None
    };
    drop(pipe);
    let a = first.await.unwrap();
    let b = match early {
        Some(result) => result.unwrap(),
        None => second.await.unwrap(),
    };
    assert_eq!(a.0, b.0);
    assert_eq!(app.metrics()["total_sessions"], 1);
    assert_eq!(app.metrics()["worker_loads"], json!([1]));
}

fn checkpoint_frame(app: &App, sid: &str, value: Value) {
    app.apply(
        FromWorker::Checkpoint {
            sid: sid.into(),
            state: Some(serde_json::value::to_raw_value(&value).unwrap()),
        },
        vec![],
    );
}

async fn dormant(app: &App) -> (String, String) {
    let (sid, _, _, rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    native_run(
        app,
        &app.worker_wire(&sid),
        json!({"busy":true, "native":{"revision":0}}),
    );
    checkpoint_frame(app, &app.worker_wire(&sid), json!({"n":1}));
    native_run(
        app,
        &app.worker_wire(&sid),
        json!({"busy":false, "native":{"revision":1,"checkpoint_revision":1,"effects":[]}}),
    );
    drop(rx);
    app.leave(&sid);
    assert!(app.sessions()[&sid].should_hibernate(Duration::ZERO));
    let wire = app.worker_wire(&sid);
    app.sessions().get_mut(&sid).unwrap().hibernate();
    (sid, wire)
}

#[tokio::test]
async fn cancelled_join_and_failed_restore_return_their_slots() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(stdins, ServerConfig::default());
    let (sid, _) = dormant(&app).await;
    let mut pipe = app.workers[0].lock().await;
    for wanted in [None, Some(sid.clone())] {
        let mut pending = Box::pin(app.join(wanted, HashMap::new(), None, None));
        tokio::select! {
            biased;
            _ = &mut pending => panic!("join bypassed the pipe"),
            _ = tokio::task::yield_now() => {}
        }
        assert_eq!(app.metrics()["worker_loads"], json!([1]));
        drop(pending);
        assert_eq!(app.metrics()["worker_loads"], json!([0]));
        assert_eq!(app.metrics()["total_sessions"], 1);
        assert_eq!(app.metrics()["hibernated_sessions"], 1);
    }
    *pipe = None;
    drop(pipe);
    assert!(
        app.join(Some(sid), HashMap::new(), None, None)
            .await
            .is_err()
    );
    assert_eq!(app.metrics()["worker_loads"], json!([0]));
    assert_eq!(app.metrics()["hibernated_sessions"], 1);
    assert_eq!(app.metrics()["checkpoint_bytes"], 7);
    tokio::time::timeout(Duration::from_secs(1), app.drain_commands())
        .await
        .unwrap();
}

#[tokio::test]
async fn admission_and_effect_bracket_the_committed_view() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(stdins, ServerConfig::default());
    let (sid, old_wire) = dormant(&app).await;
    let (_, _, _, rx) = app
        .join(Some(sid.clone()), HashMap::new(), None, None)
        .await
        .unwrap();
    let wire = app.worker_wire(&sid);
    assert_ne!(wire, old_wire);
    native_run(&app, &wire, json!({"busy":true, "native":{"revision":0}}));
    checkpoint_frame(&app, &wire, json!({"n":1}));
    native_run(
        &app,
        &wire,
        json!({"busy":false, "native":{"revision":1,"checkpoint_revision":1,"effects":[]}}),
    );
    checkpoint_frame(&app, &old_wire, json!({"old":"invalid"}));
    native_run(&app, &old_wire, json!({"busy":true, "native":{}}));
    assert_eq!(app.metrics()["stale_worker_frames"], 2);
    assert_eq!(app.metrics()["checkpoint_bytes"], 7);
    for _ in 0..2 {
        app.send_events(&sid, json!({"__palier_event__":{"id":"a"}}), None)
            .await;
    }
    drop(rx);
    app.leave(&sid);
    assert_eq!(app.metrics()["outstanding_events"], 1);
    assert!(!app.sessions()[&sid].should_hibernate(Duration::ZERO));
    native_run(
        &app,
        &wire,
        json!({"busy":true, "native":{"event":"a","command":true}}),
    );
    assert!(!app.sessions()[&sid].has_cancellable_work());
    checkpoint_frame(&app, &wire, json!({"n":2}));
    native_run(
        &app,
        &wire,
        json!({"busy":false, "native":{"event":"a","effects":["a"],"revision":2,"checkpoint_revision":2}}),
    );
    assert_eq!(app.metrics()["outstanding_events"], 1);
    assert!(!app.sessions()[&sid].should_hibernate(Duration::ZERO));
    native_run(
        &app,
        &wire,
        json!({"busy":true, "native":{"background":true}}),
    );
    checkpoint_frame(&app, &wire, json!({"n":3}));
    native_run(
        &app,
        &wire,
        json!({"busy":false, "native":{"effects":[],"revision":3,"checkpoint_revision":3}}),
    );
    assert_eq!(app.metrics()["outstanding_events"], 0);
    assert!(app.sessions()[&sid].should_hibernate(Duration::ZERO));
}

#[tokio::test]
async fn stale_or_cancelled_checkpoint_never_authorizes_sleep() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(stdins, ServerConfig::default());
    let (sid, _, _, rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    drop(rx);
    app.leave(&sid);
    for proof in [Value::Null, json!(1)] {
        native_run(
            &app,
            &app.worker_wire(&sid),
            json!({"busy":true,"native":{}}),
        );
        checkpoint_frame(&app, &app.worker_wire(&sid), json!({"n":1}));
        native_run(
            &app,
            &app.worker_wire(&sid),
            json!({"busy":false,"native":{"revision":2,"checkpoint_revision":proof}}),
        );
        assert!(!app.sessions()[&sid].should_hibernate(Duration::ZERO));
    }
    native_run(
        &app,
        &app.worker_wire(&sid),
        json!({"busy":true,"native":{}}),
    );
    checkpoint_frame(&app, &app.worker_wire(&sid), json!({"uncommitted":true}));
    native_run(
        &app,
        &app.worker_wire(&sid),
        json!({"busy":false,"cancelled":true,"native":{"revision":3,"checkpoint_revision":3}}),
    );
    assert_eq!(app.metrics()["checkpoint_bytes"], 7);
    assert!(!app.sessions()[&sid].should_hibernate(Duration::ZERO));
    app.send_events(&sid, json!({"__palier_event__":{"id":"unconfirmed"}}), None)
        .await;
    app.worker_lost(0);
    assert_eq!(app.metrics()["lost_events"], 1);
    assert_eq!(app.metrics()["outstanding_events"], 0);
}

#[tokio::test]
async fn admitted_reader_pins_only_its_original_activation() {
    let (_children, stdins) = spawn_sink_workers(1);
    let app = App::with_config(stdins, ServerConfig::default());
    let (sid, _, _, rx) = app.join(None, HashMap::new(), None, None).await.unwrap();
    let wire = app.worker_wire(&sid);
    native_run(&app, &wire, json!({"busy":true, "native":{}}));
    app.apply(
        FromWorker::Set {
            sid: wire.clone(),
            id: "orders".into(),
            parent: "main".into(),
            order: serde_json::value::to_raw_value(&[0]).unwrap(),
            widget: false,
            kind: "dataframe".into(),
            props: serde_json::value::to_raw_value(&json!({"ref":"result-orders"})).unwrap(),
        },
        vec![],
    );
    assert!(app.sessions()[&sid].remote_lease("result-orders").is_none());
    checkpoint_frame(&app, &wire, json!({}));
    native_run(
        &app,
        &wire,
        json!({"busy":false,"native":{"revision":1,"checkpoint_revision":1}}),
    );
    let lease = app.sessions()[&sid].remote_lease("result-orders").unwrap();
    drop(rx);
    app.leave(&sid);
    assert!(app.sessions()[&sid].evictable_since().is_none());
    assert_eq!(app.sessions()[&sid].sleep_blocker(), Some("reader"));
    drop(lease);
    assert!(app.sessions()[&sid].should_hibernate(Duration::ZERO));
    app.sessions().get_mut(&sid).unwrap().hibernate();
    let (_, _, _, _rx) = app
        .join(Some(sid.clone()), HashMap::new(), None, None)
        .await
        .unwrap();
    assert_ne!(wire, app.worker_wire(&sid));
    assert_eq!(
        app.remote_request(&wire, json!({"op":"export_cancel"}))
            .await
            .unwrap_err()
            .kind(),
        io::ErrorKind::NotFound
    );
}
