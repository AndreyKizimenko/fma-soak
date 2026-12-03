# L1 update-pipeline suite — 2026-12-03

Build: main (65b3dbcb9b)

| Test | Result | Details |
|---|---|---|
| test_newest_version_active | ✅ PASS | {"active": "151.0.7922.109", "versions": ["151.0.7922.109", "151.0.7922.76"]} |
| test_script_only_refresh | ✅ PASS | {"install_script": "#!/bin/sh\necho install B"} |
| test_admin_script_edit_kept | ✅ PASS | {"edit_status": 200, "install_script": "#!/bin/sh\necho admin edit"} |
| test_no_redownload_hashless | ✅ PASS | {"installer_GETs_over_2_passes": 0} |
| test_hash_mismatch_error | ⏳ KNOWN #55360 | {"status": 500, "message": "mismatch in maintained app SHA256 hash mismatch in maintained app SHA256 hash", "problems": ["status 500, expected a 4xx"]} |
| test_download_failure_error | ✅ PASS (was failing for #56891: retest it) | {"status": 408, "message": "Request Timeout The request timed out.", "problems": []} |
| test_patch_policy_follows_promotion | ✅ PASS | {"active": "2.0.0", "query_v1_has_1.0.0": true, "query_now_has_2.0.0": true, "query_still_has_1.0.0": false, "install_automation_title": true, "host_reported":  |
| test_pin_holds_on_new_release | ✅ PASS | {"pin_status": 200, "active_after_pin": "1.0.0", "active_after_release": "1.0.0", "pin_after_release": "1.0.0", "latest_status": 200, "active_after_latest": "3. |
| test_pin_moves_patch_policy | ✅ PASS | {"latest_has_2.0.0": true, "pinned_has_1.0.0": true, "pinned_still_has_2.0.0": false, "back_has_2.0.0": true} |
| test_pinned_script_refresh | ✅ PASS (was failing for #53009: retest it) | {"pin_status": 200, "pinned": "1.0.0", "install_script": "#!/bin/sh\necho install B"} |
| test_unsatisfiable_caret_rejected | ✅ PASS (was failing for #53008: retest it) | {"caret_1_status": 200, "active_after_caret_1": "1.0.0", "literal_9.9.9_status": 404, "caret_9_status": 404, "active_after_caret_9": "1.0.0", "pin_after_caret_9 |
| test_pin_uncached_version_rejected | ✅ PASS | {"cached": ["3.0.0", "1.0.0"], "active_before": "3.0.0", "pin_status": 404, "message": "Not Found specified version is not available. Available versions are lis |
| test_gitops_adds_fma | ✅ PASS | {"rc": 0, "fleet": 4, "title": 11, "version": "1.0.0", "last": "[!] gitops succeeded"} |
| test_gitops_reapply_no_redownload | ✅ PASS | {"rc": [0, 0], "installer_GETs_on_rerun": 0, "deleted_lines": []} |
| test_gitops_dry_run_no_download | ✅ PASS | {"rc": 0, "installer_GETs": 0, "fleet_created": null, "last": "[!] gitops dry run succeeded"} |
| test_gitops_duplicate_fma_rejected | ⏳ KNOWN #56507 | {"rc": 0, "last": "[!] gitops succeeded"} |
| test_gitops_caret_unsatisfiable_rejected | ✅ PASS | {"rc": 1, "server_alive": true, "last": "Error: applying software installers for fleet \"qa-g-caret\": specified major version is not available. Available versi |
| test_gitops_version_error_names_versions | ✅ PASS (was failing for #56508: retest it) | {"rc": 1, "last": "Error: applying software installers for fleet \"qa-g-caret\": specified major version is not available. Available versions are listed in the  |
| test_gitops_patch_and_install_policy_same_slug | ✅ PASS | {"rc": [0, 0], "policies": ["qa-g-pol installed", "qa-g-pol patch"], "last": "[!] gitops succeeded"} |
| test_gitops_swap_same_bundle_id | ✅ PASS | {"rc": [0, 0], "leaky_error": false, "last": "[!] gitops succeeded"} |
| test_generate_gitops_roundtrip | ✅ PASS | {"generate_rc": 0, "generate_err": "", "fleet_file": "fleets/qa-g-exp.yml", "slug_in_export": true, "reapply_rc": 0, "reapply_last": "[!] gitops succeeded", "ti |
| test_gitops_labels_reach_cached_versions | ⏳ KNOWN #59131 | {"rc": [0, 0], "fleet": 11, "title": 18, "cached": ["2.0.0", "1.0.0"], "rc_relabel": 0, "active_labels": ["qa-g-lbl-b"], "delete_old_label_status": 410, "delete |
| test_gitops_variant_swap_keeps_install_automation | ✅ PASS | {"same_apply": {"rc": [0, 0], "variant_title": 19, "automation_title": 19, "title_name_after_swap": "QA G Druva", "unresolved_warning": false, "last": "[!] gito |

New failures: none
