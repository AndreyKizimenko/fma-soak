# L1 update-pipeline suite — 2026-12-02

Build: main (73fbaaf2b4)

| Test | Result | Details |
|---|---|---|
| test_newest_version_active | ❌ FAIL | {"error": "KeyError: 'software_package'"} |
| test_script_only_refresh | ❌ FAIL | {"error": "KeyError: 'software_package'"} |
| test_admin_script_edit_kept | ❌ FAIL | {"error": "KeyError: 'software_package'"} |
| test_no_redownload_hashless | ✅ PASS | {"installer_GETs_over_2_passes": 0} |
| test_hash_mismatch_error | ⏳ KNOWN #55360 | {"status": 500, "message": "mismatch in maintained app SHA256 hash mismatch in maintained app SHA256 hash", "problems": ["status 500, expected a 4xx"]} |
| test_download_failure_error | ⏳ KNOWN #56891 | {"status": 408, "message": "dial tcp: lookup qa-dead-host.invalid on 127.0.0.53:53: no such host dial tcp: lookup qa-dead-host.invalid on 127.0.0.53:53: no such |
| test_patch_policy_follows_promotion | ❌ FAIL | {"error": "create patch policy 410: Gone"} |
| test_pin_holds_on_new_release | ❌ FAIL | {"error": "KeyError: 'software_package'"} |
| test_pin_moves_patch_policy | ❌ FAIL | {"error": "create patch policy 410: Gone"} |
| test_pinned_script_refresh | ⏳ KNOWN #53009 | {"error": "KeyError: 'software_package'"} |
| test_unsatisfiable_caret_rejected | ⏳ KNOWN #53008 | {"error": "KeyError: 'software_package'"} |
| test_pin_uncached_version_rejected | ❌ FAIL | {"error": "KeyError: 'software_package'"} |
| test_gitops_adds_fma | ❌ FAIL | {"error": "KeyError: 'software_package'"} |
| test_gitops_reapply_no_redownload | ✅ PASS | {"rc": [0, 0], "installer_GETs_on_rerun": 0, "deleted_lines": []} |
| test_gitops_dry_run_no_download | ✅ PASS | {"rc": 0, "installer_GETs": 0, "fleet_created": null, "last": "[!] gitops dry run succeeded"} |
| test_gitops_duplicate_fma_rejected | ⏳ KNOWN #56507 | {"rc": 0, "last": "[!] gitops succeeded"} |
| test_gitops_caret_unsatisfiable_rejected | ✅ PASS | {"rc": 1, "server_alive": true, "last": "Error: applying software installers for fleet \"qa-g-caret\": specified major version is not available. Available versi |
| test_gitops_version_error_names_versions | ✅ PASS (was failing for #56508: retest it) | {"rc": 1, "last": "Error: applying software installers for fleet \"qa-g-caret\": specified major version is not available. Available versions are listed in the  |
| test_gitops_patch_and_install_policy_same_slug | ❌ FAIL | {"rc": [0, 0], "policies": [], "last": "[!] gitops succeeded"} |
| test_gitops_swap_same_bundle_id | ✅ PASS | {"rc": [0, 0], "leaky_error": false, "last": "[!] gitops succeeded"} |
| test_generate_gitops_roundtrip | ✅ PASS | {"generate_rc": 0, "generate_err": "", "fleet_file": "fleets/qa-g-exp.yml", "slug_in_export": true, "reapply_rc": 0, "reapply_last": "[!] gitops succeeded", "ti |
| test_gitops_labels_reach_cached_versions | ⏳ KNOWN #59131 | {"error": "KeyError: 'software_package'"} |
| test_gitops_variant_swap_keeps_install_automation | ❌ FAIL | {"same_apply": {"rc": [0, 0], "variant_title": 19, "automation_title": null, "title_name_after_swap": "QA G Druva", "unresolved_warning": false, "last": "[!] gi |

New failures: test_newest_version_active, test_script_only_refresh, test_admin_script_edit_kept, test_patch_policy_follows_promotion, test_pin_holds_on_new_release, test_pin_moves_patch_policy, test_pin_uncached_version_rejected, test_gitops_adds_fma, test_gitops_patch_and_install_policy_same_slug, test_gitops_variant_swap_keeps_install_automation
