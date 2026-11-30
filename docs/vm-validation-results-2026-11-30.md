# Phase 1 disposable VM results, 2026-11-30

Revision tested was `49ec761` plus the uncommitted Phase 1 handoff changes, including
`tools/validate-sandbox-temporal.py`. The operator verified the bundle and patch checksums.
The VM ran Fedora 45, Podman 6.1.3 and crun 1.29.1 with SELinux enforcing.

| Handoff step | Result |
|---|---|
| 0–1, platform and deploy | Deployed on the second try with the deployer reaching the VM through `host.containers.internal`. The control, sandbox and two agent workers and Podman socket were active. |
| 2, rootless suite | 366 passed, 3 failed, 2 skipped. The legacy Git ownership test failed on Git 2.56.1. The mount-options case and one Temporal route-dispatch RPC timeout passed when rerun with pytest temporary storage under the home directory. |
| 3, host mounts | 16 failed checks. The first mount refusal was the read-only `/crun/.empty-directory` mount on `/proc/acpi`. The diagnostic mount table also showed null masks from the container's `/dev` tmpfs. |
| 4–6, injected mount, offline networking and cleanup | Pending. The operator stopped at step 3. |

Rerun the rootless suite and handoff step 3 with the revised guard and Git ownership
check. If step 3 passes, continue through steps 4–6 on the disposable VM and export the evidence.

For any legacy runs exposed to the earlier adoption code, restart items from a trusted
checkout before resuming them. Review any branches already published by those runs.
The new adoption path prevents future partial publication of the sidecar. Existing
sidecars lack a record of whether adoption completed under the old code.

The local evidence archive is `results/pac-vm-evidence-20261130T142449Z.tgz`.
Its SHA-256 is `c3f09764b1e907e1abca487b50f904500240210800f74e83a26b30e6654fc5df`.
