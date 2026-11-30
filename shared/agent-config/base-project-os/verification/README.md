# Feature Verification Map

This project keeps its feature map here so agents can reason from behavior to
code and tests without scanning the whole repository.

Start with `feature-index.json`, then open the selected JSON under `features/`
and its `project-os/contexts/features/` card. Each spec records `status`:
`mapped` means the flow and existing coverage are inventoried; `covered` means
an executable verification suite is registered and passing. Do not mark a
feature covered until its test path exists.

When adding or changing a feature, update its spec in the same change. Keep
flow nodes small, point them at real source paths, list real test paths in
`coverage`, and restrict `repairPaths` to the feature's owned code. Agent loops
must read this registry before editing and must stop when a feature is only
mapped or its verification prerequisites are missing.
