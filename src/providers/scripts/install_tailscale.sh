# Installs Tailscale on a box that lacks it. POSIX sh: the tailnet bootstrap
# starts with it, and template builders run it on its own. It assumes root:
# as a user, the installer's own sudo would get the proxy back through pam_env.
set -eu
if ! command -v tailscale >/dev/null 2>&1; then
  tailscale_installer="$(mktemp)"
  trap 'rm -f "$tailscale_installer"' EXIT
  # HTTPS_PROXY may be a tailnet address, which the box reaches only after it joins.
  env -u HTTPS_PROXY -u https_proxy curl -fsSL https://tailscale.com/install.sh -o "$tailscale_installer"
  env -u HTTPS_PROXY -u https_proxy TRACK=stable sh "$tailscale_installer"
fi
