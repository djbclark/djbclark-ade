### Changed

- Added Kubernetes routing to the `vm-and-containers` and `kiri` skills: Kiri's built-in k3s (`kiri k8s`) is the machine's only
  Kubernetes (no separate k3s, kind, minikube or k3d install), kind is for CI only, a Tart guest runs multi-node experiments,
  and the skills cover the Traefik `80`/`443` versus Caddy check, the `--lan` approval gate, and the missing `kubectl` (#PR)
