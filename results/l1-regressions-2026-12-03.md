# L1 regressions vs the release — 2026-12-03

Baseline: **4.96.0 (74050d0ebf)** (16/23 pass)
- **rc** 5.0.0-rc.2612022138 (219e695427): **test_admin_script_edit_kept**, **test_gitops_adds_fma**, **test_gitops_patch_and_install_policy_same_slug**, **test_gitops_variant_swap_keeps_install_automation**, **test_newest_version_active**, **test_patch_policy_follows_promotion**, **test_pin_holds_on_new_release**, **test_pin_moves_patch_policy**, **test_pin_uncached_version_rejected**, **test_script_only_refresh**
- **main** main (d71659e7b2): **test_admin_script_edit_kept**, **test_gitops_adds_fma**, **test_gitops_patch_and_install_policy_same_slug**, **test_gitops_variant_swap_keeps_install_automation**, **test_newest_version_active**, **test_patch_policy_follows_promotion**, **test_pin_holds_on_new_release**, **test_pin_moves_patch_policy**, **test_pin_uncached_version_rejected**, **test_script_only_refresh**

Each one passed on the release: a release blocker until shown otherwise (check the test isn't flaky by re-running the target, then find the commit with git bisect between the two revisions).
