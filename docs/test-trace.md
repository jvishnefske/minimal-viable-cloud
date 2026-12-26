# MVC Unit Test Coverage Trace (`harness/` & `scripts/`)

Generated via:

```bash
COVERAGE_CORE=ctrace pytest -m unit --cov=harness --cov=scripts --cov-branch --cov-context=test --cov-report=term-missing -q
```

> Note: Python 3.14 defaults `coverage` to `sysmon`, which emits `no-sysmon-context` and omits dynamic per-test contexts; setting `COVERAGE_CORE=ctrace` produces exact line-to-test mappings.

## Coverage Summary (Before vs. After)

| Module | Before (Branch+Line) | After (Branch+Line) | Delta | Notes |
|---|---:|---:|---:|---|
| `harness/__init__.py` | 100% | 100% | 0% | Package marker |
| `harness/airgap_http_server.py` | 81% | 89% | +8% | Added tests for `main()` missing-env exit & `_sd_notify` |
| `harness/config.py` | 96% | 100% | +4% | Covered network/broadcast IP, non-dict guest, IPv6 subnet |
| `harness/images.py` | 9% | 42% | +33% | Added tests for `pick_free_port`, `load_airgap_manifest`, `ensure_ssh_keypair`, `download_file`, `ensure_qcow2_compressed`, `create_nocloud_iso`, `_wait_ssh` |
| `harness/observability.py` | 50% | 94% | +44% | Added tests for malformed traces, TraceQL search, Grafana health, Prometheus scalar/wait, log collection/HTML render, and all 4 evidence screenshots |
| `harness/proxmox.py` | 22% | 52% | +30% | Added tests for password gen, `_terminate_proc`, properties, SSH/SCP/VM ops, reactive `start_port_forward`, `_wait_pve_ssh`, `_wait_pve_services`, `api_get`, template cache |
| `harness/rolling.py` | 56% | 96% | +40% | Added tests for `ContinuousLoadTester` + `wait_for_samples`, etcd probe/query, reactive `wait_for_etcd_quorum_and_stability`, `HA_LB_SCRIPT`, `other_error` |
| `harness/tls.py` | 100% | 100% | 0% | Already fully covered |
| `harness/waiting.py` | _(new)_ | 79% | new | Reactive log/stream/process/inotify/sd_notify primitives tested with fake streams, fake clocks, pipes, sockets, and inotify |
| `scripts/compare_os_sloc.py` | 89% | 98% | +9% | Added multi-line block comment, multi-line Python docstring, ignored dirs, `other` category, and `None` delta formatting |
| `scripts/prepare_airgap_bundle.py` | 51% | 51% | 0% | Untouched by design (parallel airgap bundle refactor) |
| **TOTAL** | **50%** (63 passed, 4.61s) | **75%** (89 passed, 3.58s) | **+25%** | Faster despite +26 tests because unit tests no longer call `time.sleep` |

## Test Suite Refactoring & Cleanup

### Removed dead/redundant tests
- **`tests/test_unit_helpers.py::test_pinned_session_accepts_only_the_pinned_cert`**: Unmarked (missing `@pytest.mark.unit`, so always deselected by `-m unit`) and imported deleted `harness.proxmox._FingerprintAdapter`, superseded by `tests/test_security_helpers.py::test_pve_api_cert_is_valid_for_loopback` and `test_airgap_server_rejected_without_session_ca`.

### Added unit test modules & expansions
- `tests/test_unit_waiting.py`: Fake-stream / fake-clock / real-pipe / inotify / `NOTIFY_SOCKET` tests for `harness/waiting.py` and `iac/terraform/scripts/wait_guest_ssh.py`.
- `tests/test_unit_observability.py`: Malformed trace parsing, TraceQL search + timeout, reactive Grafana health & Prometheus metric waits, `collect_mvc_logs`, `render_logs_html`, and mocked Playwright screenshot capture for trace, logs, Prometheus, and dashboard.
- `tests/test_unit_proxmox_and_images.py`: Unit tests for `harness/proxmox.py` and `harness/images.py` helpers, reactive port-forward log matching, and inotify serial-log SSH waiting.
- Expanded `tests/test_unit_rolling.py`, `tests/test_security_helpers.py`, and `tests/test_compare_os_sloc.py` to close uncovered branches and exercise `ContinuousLoadTester.wait_for_samples` against a local ephemeral `ThreadingHTTPServer`.

## Per-Module Function-to-Test Trace

### `harness/__init__.py`
- No executable statements (package marker).

### `harness/airgap_http_server.py`
- Statements: 69/77 (89.6%) | Uncovered lines: `110-116, 120` (`main()` blocking `serve_forever()` loop and `__main__` guard; exercised in e2e via `mvc-airgap-http.service`).

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `resolve_artifact` | L32-50 | 14/14 | `test_security_helpers.py::test_airgap_server_serves_over_verified_tls`, `test_security_helpers.py::test_pve_api_cert_is_valid_for_loopback`, `test_security_helpers.py::test_resolve_artifact_stays_inside_root` |
| `AirgapHandler.do_GET` | L56-67 | 12/12 | `test_security_helpers.py::test_airgap_server_serves_over_verified_tls`, `test_security_helpers.py::test_pve_api_cert_is_valid_for_loopback` |
| `AirgapHandler.log_message` | L69-70 | 1/1 | `test_security_helpers.py::test_airgap_server_serves_over_verified_tls`, `test_security_helpers.py::test_pve_api_cert_is_valid_for_loopback` |
| `server_tls_context` | L78-83 | 5/5 | `test_security_helpers.py::test_airgap_server_rejected_without_session_ca`, `test_security_helpers.py::test_airgap_server_serves_over_verified_tls`, `test_security_helpers.py::test_pve_api_cert_is_valid_for_loopback` |
| `make_server` | L86-90 | 5/5 | `test_security_helpers.py::test_airgap_server_rejected_without_session_ca`, `test_security_helpers.py::test_airgap_server_serves_over_verified_tls`, `test_security_helpers.py::test_pve_api_cert_is_valid_for_loopback` |
| `_sd_notify` | L93-101 | 8/8 | `test_security_helpers.py::test_airgap_server_main_requires_tls_and_sd_notify` |
| `main` | L104-116 | 6/13 | `test_security_helpers.py::test_airgap_server_main_requires_tls_and_sd_notify` |

### `harness/config.py`
- Statements: 138/138 (100.0%) | Branches: 28/28 (100.0%) | Uncovered lines: `none`

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `_require_str` | L78-82 | 5/5 | `test_security_helpers.py::test_dnsmasq_conf_lists_every_guest`, `test_security_helpers.py::test_network_plan_rejects_bad_values`, `test_security_helpers.py::test_network_plan_requires_tables`, `test_security_helpers.py::test_repo_network_plan_loads_and_matches_guest_config` |
| `_host_in` | L85-91 | 7/7 | `test_security_helpers.py::test_dnsmasq_conf_lists_every_guest`, `test_security_helpers.py::test_network_plan_rejects_bad_values`, `test_security_helpers.py::test_network_plan_requires_tables`, `test_security_helpers.py::test_repo_network_plan_loads_and_matches_guest_config` |
| `_parse_guest` | L94-106 | 13/13 | `test_security_helpers.py::test_dnsmasq_conf_lists_every_guest`, `test_security_helpers.py::test_network_plan_rejects_bad_values`, `test_security_helpers.py::test_network_plan_requires_tables`, `test_security_helpers.py::test_repo_network_plan_loads_and_matches_guest_config` |
| `parse_network_plan` | L109-148 | 26/26 | `test_security_helpers.py::test_dnsmasq_conf_lists_every_guest`, `test_security_helpers.py::test_network_plan_rejects_bad_values`, `test_security_helpers.py::test_network_plan_requires_tables`, `test_security_helpers.py::test_repo_network_plan_loads_and_matches_guest_config` |
| `load_network_plan` | L151-154 | 3/3 | `test_security_helpers.py::test_repo_network_plan_loads_and_matches_guest_config` |
| `dnsmasq_bridge_conf` | L249-260 | 4/4 | `test_security_helpers.py::test_dnsmasq_conf_lists_every_guest`, `test_security_helpers.py::test_with_dnsmasq_conf_keeps_heredoc_indentation` |
| `with_dnsmasq_conf` | L267-276 | 9/9 | `test_security_helpers.py::test_with_dnsmasq_conf_keeps_heredoc_indentation` |

### `harness/images.py`
- Statements: 109/252 (43.3%) | Uncovered lines: `137-138, 161, 191-192, 204-216, 220-251, 255-272, 277-306, 352, 410-604` (online image fetchers, `nix build`, and full QEMU Debian-to-PVE base-image baker).

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `pick_free_port` | L47-50 | 4/4 | `test_unit_proxmox_and_images.py::test_images_helpers_port_keys_download_and_manifest` |
| `load_airgap_manifest` | L53-91 | 14/14 | `test_unit_proxmox_and_images.py::test_images_helpers_port_keys_download_and_manifest` |
| `ensure_ssh_keypair` | L94-106 | 9/9 | `test_unit_proxmox_and_images.py::test_images_helpers_port_keys_download_and_manifest` |
| `download_file` | L109-133 | 24/24 | `test_unit_proxmox_and_images.py::test_images_helpers_port_keys_download_and_manifest` |
| `ensure_debian_cloud_image` | L136-138 | 1/3 | _uncovered (online bundle prep)_ |
| `ensure_qcow2_compressed` | L141-199 | 17/20 | `test_unit_proxmox_and_images.py::test_images_qcow2_iso_and_wait_ssh` |
| `_qcow2_to_raw_zst` | L202-216 | 1/13 | _uncovered (online bundle prep)_ |
| `ensure_fedora_coreos_image` | L219-251 | 1/29 | _uncovered (online bundle prep)_ |
| `ensure_ubuntu_core_image` | L254-272 | 1/17 | _uncovered (online bundle prep)_ |
| `ensure_nixos_image` | L275-306 | 1/24 | _uncovered (online bundle prep)_ |
| `create_nocloud_iso` | L309-341 | 12/12 | `test_unit_proxmox_and_images.py::test_images_qcow2_iso_and_wait_ssh` |
| `_ssh_cmd` | L344-379 | 1/2 | _uncovered (subprocess SSH wrapper)_ |
| `_wait_ssh` | L382-400 | 7/7 | `test_unit_proxmox_and_images.py::test_images_qcow2_iso_and_wait_ssh` |
| `ensure_pve_base_image` | L403-604 | 1/59 | _uncovered (online QEMU PVE baker)_ |

### `harness/observability.py`
- Statements: 309/321 (96.3%) | Uncovered lines: `47, 207, 215, 218, 223, 261, 322, 460-461, 467-486` (`k8s_env` subprocess streaming branches exercised by live e2e; non-200 TraceQL search cooldown edges).

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `_string_attrs` | L44-55 | 10/11 | `test_unit_helpers.py::test_extract_and_verify_per_hop_istio_trace`, `test_unit_helpers.py::test_wait_for_otel_trace_handles_non_json_then_matches_exact_trace_id`, `test_unit_observability.py::test_extract_trace_details_tolerates_malformed_and_detects_upstream_cluster_proxy`, `test_unit_observability.py::test_wait_for_otel_trace_search_mode_and_timeout` |
| `_dict_list` | L58-63 | 5/5 | `test_unit_helpers.py::test_extract_and_verify_per_hop_istio_trace`, `test_unit_observability.py::test_extract_trace_details_tolerates_malformed_and_detects_upstream_cluster_proxy`, `test_unit_observability.py::test_wait_for_otel_trace_search_mode_and_timeout` |
| `_batch_spans` | L66-68 | 2/2 | `test_unit_helpers.py::test_extract_and_verify_per_hop_istio_trace`, `test_unit_observability.py::test_extract_trace_details_tolerates_malformed_and_detects_upstream_cluster_proxy` |
| `_span_is_proxy` | L71-75 | 5/5 | `test_unit_helpers.py::test_extract_and_verify_per_hop_istio_trace`, `test_unit_observability.py::test_extract_trace_details_tolerates_malformed_and_detects_upstream_cluster_proxy` |
| `_batch_resource` | L78-93 | 15/15 | `test_unit_helpers.py::test_extract_and_verify_per_hop_istio_trace`, `test_unit_observability.py::test_extract_trace_details_tolerates_malformed_and_detects_upstream_cluster_proxy` |
| `extract_trace_details` | L96-122 | 16/16 | `test_unit_helpers.py::test_extract_and_verify_per_hop_istio_trace`, `test_unit_observability.py::test_extract_trace_details_tolerates_malformed_and_detects_upstream_cluster_proxy` |
| `trace_matches_istio_and_rpc` | L125-155 | 6/6 | `test_unit_helpers.py::test_extract_and_verify_per_hop_istio_trace`, `test_unit_observability.py::test_wait_for_otel_trace_search_mode_and_timeout` |
| `_TraceWait.*` | L163-233 | 46/50 | `test_unit_helpers.py::test_wait_for_otel_trace_handles_non_json_then_matches_exact_trace_id`, `test_unit_observability.py::test_wait_for_otel_trace_search_mode_and_timeout` |
| `wait_for_otel_trace` | L236-284 | 11/12 | `test_unit_helpers.py::test_wait_for_otel_trace_handles_non_json_then_matches_exact_trace_id`, `test_unit_observability.py::test_wait_for_otel_trace_search_mode_and_timeout` |
| `_find_chromium` | L287-291 | 5/5 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |
| `_wait_for_grafana_health` | L294-333 | 18/19 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright`, `test_unit_observability.py::test_wait_for_grafana_health_and_prometheus_metrics` |
| `_wait_for_grafana_render_settled` | L336-346 | 4/4 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |
| `_wait_for_canvases` | L349-357 | 2/2 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |
| `capture_grafana_trace_screenshot` | L360-418 | 26/26 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |
| `query_prometheus_scalar` | L421-429 | 8/8 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright`, `test_unit_observability.py::test_wait_for_grafana_health_and_prometheus_metrics` |
| `wait_for_istio_metrics` | L432-488 | 17/22 | `test_unit_observability.py::test_wait_for_grafana_health_and_prometheus_metrics` |
| `capture_grafana_dashboard_screenshot` | L491-524 | 22/22 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |
| `capture_prometheus_query_screenshot` | L527-587 | 25/25 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |
| `collect_mvc_logs` | L590-611 | 9/9 | `test_unit_observability.py::test_collect_and_render_mvc_logs`, `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |
| `render_logs_html` | L614-649 | 9/9 | `test_unit_observability.py::test_collect_and_render_mvc_logs`, `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |
| `capture_logs_evidence_screenshot` | L652-688 | 21/21 | `test_unit_observability.py::test_evidence_screenshot_helpers_with_mock_playwright` |

### `harness/proxmox.py`
- Statements: 171/320 (53.4%) | Uncovered lines: `81-86, 104-125, 156, 172-227, 230-249, 374-379, 405-415, 445-482, 485-518, 531-598, 602-689, 694-760, 782-814, 825-859` (live nested-KVM QEMU launch/teardown, Proxmox TLS/Ceph/airgap staging scripts — exercised end-to-end by `pytest -m e2e`).

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `_generate_random_password` | L63-65 | 3/3 | `test_unit_proxmox_and_images.py::test_proxmox_password_terminate_and_properties` |
| `_write_secret_file` | L68-76 | 7/7 | `test_unit_helpers.py::test_write_secret_file_mode_0600` |
| `_set_pdeathsig_sigterm` | L79-86 | 1/7 | _uncovered (QEMU child `preexec_fn`, e2e)_ |
| `_terminate_proc` | L89-97 | 9/9 | `test_unit_proxmox_and_images.py::test_proxmox_password_terminate_and_properties`, `test_unit_proxmox_and_images.py::test_proxmox_start_port_forward_reactive_and_failure`, `test_unit_proxmox_and_images.py::test_proxmox_wait_pve_ssh_and_services_and_template` |
| `ProxmoxHarness.__init__` | L103-125 | 1/21 | _uncovered (e2e session fixture)_ |
| `ProxmoxHarness.{api_base,airgap_http_base,ca_cert_path,airgap_ca_pem,oci_registry_addr,pki}` | L128-152 | 14/14 | `test_unit_proxmox_and_images.py::test_proxmox_password_terminate_and_properties`, `test_unit_proxmox_and_images.py::test_proxmox_wait_pve_ssh_and_services_and_template` |
| `ProxmoxHarness._atexit_cleanup` | L154-159 | 5/6 | `test_unit_proxmox_and_images.py::test_proxmox_wait_pve_ssh_and_services_and_template` |
| `ProxmoxHarness._prepare_session_service_image` | L161-169 | 8/8 | `test_unit_helpers.py::test_prepare_session_service_image_validates_repo_tag` |
| `ProxmoxHarness.{start,stop}` | L171-249 | 2/35 | _uncovered (live QEMU lifecycle, e2e)_ |
| `ProxmoxHarness.{_ssh_base_args,pve_ssh,pve_scp,_proxy_jump_arg,guest_ssh}` | L251-336 | 21/21 | `test_unit_proxmox_and_images.py::test_proxmox_ssh_scp_guest_ssh_and_vm_ops` |
| `ProxmoxHarness.{start_port_forward,stop_port_forward}` | L338-384 | 19/23 | `test_unit_proxmox_and_images.py::test_proxmox_start_port_forward_reactive_and_failure` |
| `ProxmoxHarness.{_check_qemu_alive,_wait_pve_ssh,_wait_pve_services}` | L386-441 | 21/26 | `test_unit_proxmox_and_images.py::test_proxmox_wait_pve_ssh_and_services_and_template` |
| `ProxmoxHarness.{_configure_tls,_configure_random_password_and_auth,_configure_networking_and_http_server,_stage_airgap_artifacts_on_pve,_configure_ceph,start_ha_load_balancer}` | L443-859 | 6/75 | _uncovered (remote Proxmox provisioning scripts, e2e)_ |
| `ProxmoxHarness.api_get` | L520-528 | 4/4 | `test_unit_proxmox_and_images.py::test_proxmox_wait_pve_ssh_and_services_and_template` |
| `ProxmoxHarness.ensure_guest_template_in_ceph` | L762-814 | 8/19 | `test_unit_proxmox_and_images.py::test_proxmox_wait_pve_ssh_and_services_and_template` |
| `ProxmoxHarness.{stop_ha_load_balancer,power_off_vm,power_on_vm,destroy_vm}` | L861-884 | 11/11 | `test_unit_proxmox_and_images.py::test_proxmox_ssh_scp_guest_ssh_and_vm_ops` |

### `harness/rolling.py`
- Statements: 271/277 (97.8%) | Uncovered lines: `429-430, 444, 705-714` (`RequestException` error branch in `_worker`, `pause_between_requests_s > 0` branch, and `k8s_env` `kubectl get leases --watch` branch exercised in rolling e2e).

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `percentile`, `classify_error` | L279-304 | 22/22 | `test_unit_rolling.py::test_percentile_and_error_classification`, `test_unit_rolling.py::test_build_and_save_rolling_audit` |
| `ContinuousLoadTester.*` | L310-446 | 91/94 | `test_unit_rolling.py::test_continuous_load_tester_reactive_wait_for_samples` |
| `summarize_samples`, `build_rolling_audit`, `format_audit_markdown`, `save_rolling_audit` | L449-539 | 37/37 | `test_unit_rolling.py::test_build_and_save_rolling_audit` |
| `_etcd_probe_script`, `parse_etcd_probe_output`, `_probe_etcd_member`, `query_etcd_member_health` | L547-639 | 52/52 | `test_unit_pins_and_etcd.py::test_parse_etcd_probe_output_*`, `test_unit_rolling.py::test_etcd_probe_query_and_reactive_stability_wait` |
| `_EtcdStability.observe`, `wait_for_etcd_quorum_and_stability` | L651-718 | 29/32 | `test_unit_pins_and_etcd.py::test_etcd_stability_needs_two_matching_healthy_probes`, `test_unit_rolling.py::test_etcd_probe_query_and_reactive_stability_wait` |

### `harness/tls.py`
- Statements: 61/61 (100.0%) | Branches: 10/10 (100.0%) | Uncovered lines: `none`

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `SessionPki.ca_pem`, `_openssl`, `_new_key`, `_issue_server_cert`, `create_session_pki` | L43-156 | 28/28 | `test_security_helpers.py::test_session_pki_keys_are_owner_only` |
| `subject_alt_names` | L56-70 | 14/14 | `test_security_helpers.py::test_subject_alt_names_validates_entries`, `test_security_helpers.py::test_session_pki_keys_are_owner_only` |

### `harness/waiting.py`
- Statements: 219/264 (83.0%) | Uncovered lines: `89-91, 94-96, 99-101, 116, 146, 173, 177-179, 246-247, 296, 309, 314-319, 324, 334-335, 343-344, 349, 352, 355-360, 398, 403-404, 420, 426, 444, 447-448` (partial-buffer flush on deadline/EOF, SIGKILL fallback on hung child, `inotify` libc errno / EAGAIN error paths, and file truncation fallback).

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `sd_notify` | L42-54 | 9/9 | `test_unit_waiting.py::test_sd_notify_unset_and_unix_socket` |
| `_stream_fileno`, `_compile_pattern`, `_iter_stream_lines`, `_read_lines_selectable` | L57-123 | 38/48 | `test_unit_waiting.py::test_wait_for_log_*`, `test_unit_waiting.py::test_wait_for_stream_condition_over_real_pipe`, `test_unit_waiting.py::test_wait_for_process_log_and_condition` |
| `wait_for_stream_condition`, `wait_for_log` | L126-168 | 16/17 | `test_unit_waiting.py::test_wait_for_log_*`, `test_unit_waiting.py::test_wait_for_stream_condition_over_real_pipe`, `test_unit_proxmox_and_images.py::test_proxmox_start_port_forward_reactive_and_failure` |
| `_terminate_child`, `wait_for_process_condition`, `wait_for_process_log` | L171-234 | 16/20 | `test_unit_waiting.py::test_wait_for_process_log_and_condition` |
| `drain_stream_async` | L237-251 | 10/12 | `test_unit_waiting.py::test_drain_stream_async`, `test_unit_proxmox_and_images.py::test_proxmox_start_port_forward_reactive_and_failure` |
| `wait_until`, `wait_with_process_stream` | L254-324 | 30/38 | `test_unit_waiting.py::test_wait_until_and_wait_with_process_stream`, `test_unit_observability.py::*`, `test_unit_rolling.py::*` |
| `_InotifyWatcher.*`, `wait_for_file_log` | L330-450 | 72/92 | `test_unit_waiting.py::test_wait_for_file_log_inotify_offset_prompt_and_abort`, `test_unit_proxmox_and_images.py::test_proxmox_wait_pve_ssh_and_services_and_template`, `test_unit_proxmox_and_images.py::test_images_qcow2_iso_and_wait_ssh` |

### `scripts/compare_os_sloc.py`
- Statements: 135/138 (97.8%) | Uncovered lines: `185-186, 251` (defensive `relative_to` `ValueError` fallback and `__main__` guard).

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `_syntax_for`, `_is_line_comment`, `_code_after`, `_is_code_line`, `count_text_sloc`, `count_file_sloc` | L62-116 | 37/37 | `test_compare_os_sloc.py::test_count_file_sloc_ignores_blanks_and_comments`, `test_compare_os_sloc.py::test_block_comment_edge_cases` |
| `_candidate_files`, `_iter_source_files`, `_categorize`, `compare_os_sloc` | L119-205 | 50/52 | `test_compare_os_sloc.py::test_compare_os_sloc_across_three_os_targets`, `test_compare_os_sloc.py::test_symlinked_source_outside_root_is_not_counted`, `test_compare_os_sloc.py::test_block_comment_edge_cases` |
| `_format_delta`, `format_sloc_table`, `main` | L208-247 | 25/25 | `test_compare_os_sloc.py::test_compare_os_sloc_across_three_os_targets`, `test_compare_os_sloc.py::test_main_prints_table_and_json_for_this_repo`, `test_compare_os_sloc.py::test_main_has_no_path_argument`, `test_compare_os_sloc.py::test_block_comment_edge_cases` |

### `scripts/prepare_airgap_bundle.py`
- Statements: 144/263 (54.8%) | Uncovered lines: `59, 92, 100-104, 114-120, 133-148, 152-157, 172-214, 232-258, 287-312, 335-347, 352-364, 377, 410-439, 468` (online download/skopeo/unsquashfs/tofu-mirror paths; script left untouched per job scope).

| Symbol | Lines | Stmts Covered | Covering Unit Tests |
|---|---:|---:|---|
| `_harness`, `_sha256_file`, `_list_files`, `_safe_tar_name`, `_normalize_image_ref`, `build_manifest`, `main` | L57-464 | 40/41 | `test_unit_airgap_bundle.py::test_build_manifest_*`, `test_unit_airgap_bundle.py::test_normalize_image_ref_and_safe_tar_name`, `test_unit_airgap_bundle.py::test_main_manifest_only_writes_to_separate_output_without_network` |
| `find_image_refs`, `missing_microk8s_images`, `extract_manifest_images`, `_extract_tar_member`, `discover_remote_image_refs` | L217-378 | 37/38 | `test_security_helpers.py::test_find_image_refs_and_required_microk8s_images`, `test_unit_airgap_bundle.py::test_extract_manifest_images_validates_pinned_istio_tag`, `test_unit_airgap_bundle.py::test_extract_tar_member_and_cached_prepare_steps` |
| `skopeo_pull_tar`, `prepare_k3s_airgap`, `download_snap_with_assertions`, `prepare_oci_registry_binary` | L107-347 | 27/72 | `test_unit_airgap_bundle.py::test_extract_tar_member_and_cached_prepare_steps` (cached fast-paths) |
| `_skopeo_copy`, `_fetch_artifacts`, `_snap_get`, `inspect_microk8s_snap`, `prepare_flux_and_istio_manifests`, `prepare_terraform_providers`, `_prepare_bundle` | L91-439 | 7/78 | _uncovered (online bundle builder)_ |
