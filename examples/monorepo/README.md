# Multi-package fixture

A tiny monorepo for trying `verifyctl` on packages with dependencies: `api` and `web` depend on
`core`; `docs` declares no tier. Nothing here needs a toolchain beyond `sh`.

```sh
cp -r examples/monorepo /path/to/scratch/monorepo && cd /path/to/scratch/monorepo
git init -q -b main && git add -A && git commit -q -m fixture
git remote add origin https://github.com/example/monorepo.git
```

Enable it in a scratch user config (`repos: {github.com/example/monorepo: {enabled: true}}` in
`$XDG_CONFIG_HOME/verifyctl/config.yaml`), then change a file under `libs/core` and run
`verifyctl run --tier lite`: `core`, `api` and `web` are selected, `docs` is not.
