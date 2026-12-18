# registry-lite-ui

A web UI for a plain `registry:2` that browses, copies, moves and deletes images, and optionally browses a GitLab PyPI index.

![Recent changes across containers and PyPI](docs/screenshots/overview.png)
![A repository's tags, newest first](docs/screenshots/tags.png)
![Tags on one digest joined by a line](docs/screenshots/digest-link.png)
![A tag with its image, pinned tag and pinned references](docs/screenshots/tag-detail.png)
![Only the repositories that hold Helm charts](docs/screenshots/helm-filter.png)
![Pull and install commands for a Helm chart](docs/screenshots/helm-install.png)
![Delete several tags at once](docs/screenshots/bulk-delete.png)
![Copy to another repository](docs/screenshots/copy.png)
![A PyPI package's versions](docs/screenshots/pypi-package.png)
![A PyPI version's files](docs/screenshots/pypi-version.png)

## Requirements

- Docker Compose v2, or podman-compose 1.2+ (the auth overrides use `!reset`).
- `registry:2` (distribution 2.8) with `REGISTRY_STORAGE_DELETE_ENABLED=true` for move and delete. Browse and copy work without it. No token-auth registries.
- For PyPI: GitLab 16+ with the PyPI package registry.
- linux/amd64 or linux/arm64.

## Config

Set on the `registry-lite-ui` service. The full set is `Config` in `app/server.py` and `Source` in `app/pypi.py`.

| Req | Name | Default | Purpose |
|---|---|---|---|
| Required | `REGISTRY_URL` | `http://registry:5000` | The only registry the UI talks to. |
| Optional | `UI_REGISTRY_HOST` | host:port of `REGISTRY_URL` | The registry address clients type, used in the pull and push commands. |
| Optional | `UI_ALLOWED_HOSTS` | compose: `localhost,127.0.0.1,[::1]` | `Host` allowlist against DNS rebinding. Set it to the name users type. |
| Optional | `UI_BIND`, `UI_PORT`, `REGISTRY_PORT` | `127.0.0.1`, `8080`, `5000` | Host publish address and ports. The UI is loopback-only until `UI_BIND` is set. |
| Optional | `UI_READONLY` | `false` | Hides and refuses copy, move and delete. |
| Optional | `PUID`/`UID`, `PGID`/`GID` | `65534` | The uid and gid the UI runs as, linuxserver-style: the image starts as root and drops to them at the start, before reading any key or secret or binding. No `user:` line, init container or chown step is needed. `PUID`/`PGID` win over `UID`/`GID`; a missing group defaults to the uid. `PUID=0 PGID=0` stays root, to read a storage directory a non-root uid cannot. Non-integer values fail at start. |
| Optional | `UI_ENVIRONMENTS` | `dev,test,uat,staging,prod` | Stage prefixes, in order, offered as promote shortcuts in Copy to and Move to. |
| Optional | `UI_REGISTRY_STORAGE` | empty | Host path or volume of the registry data, shown in the garbage collection commands in Help. |
| Optional | `UI_REGISTRY_STORAGE_MOUNT` | compose: `/registry` | Path inside the UI container where the registry's filesystem storage (its `/var/lib/registry`) is mounted read-only. Adds when each layer was pushed and last used, each tag's history and the on-disk total. Empty, or not a directory: both are left out. |
| Optional | `UI_USAGE_INTERVAL` | `3600` | Seconds between storage scans for the Storage view: sizes, last used times and one point of the growth history. `0` turns the view off. Values under 60 count as 60. |
| Optional | `UI_BIN_DAYS` | `7` | Days a deleted tag stays in the Bin and can be restored. `0` turns the Bin off: Delete removes at once, as before. |
| Optional | `UI_REGISTRY_SERVICE` | compose: `registry` | Compose service name of the registry, shown in the compose form of the garbage collection commands in Help. |
| Optional | `UI_POLL_INTERVAL`, `UI_MAX_EVENTS`, `UI_MAX_EVENT_DAYS` | `30`, `1000`, `30` | Seconds between registry walks, and the Recent history caps. |
| Optional | `UI_POLL_BURST`, `UI_POLL_BURST_MAX` | `5`, `600` | While a push has uploaded layers but not its manifest (the repository is listed, its tags answer 404), walk every `UI_POLL_BURST` seconds instead, for at most `UI_POLL_BURST_MAX` seconds from when it was first seen. `0` turns it off. A new tag in a repository that already has tags shows at the next normal walk. |
| Optional | `UI_POLL_MIN` | `10` | The shortest walk interval a viewer may pick in Settings, Refresh interval. The pick holds while that viewer's tab is open and visible, the shortest pick wins for every viewer, and a pick never makes the walk slower than `UI_POLL_INTERVAL`. Values under 10 count as 10. |
| Optional | `LOG_LEVEL` | `info` | `debug` adds a line per walk, per tag found by the first walk (which push time it got), per tag history that cannot be read and per manifest read over the API instead of the storage. At every level, a start with `UI_REGISTRY_STORAGE_MOUNT` logs `storage probe:` lines (each directory the storage features read, and one tag link) and each storage scan logs a `usage scan:` summary. |
| When the registry has basic auth | `REGISTRY_USER`, `REGISTRY_PASSWORD_FILE` | empty | Registry credentials. See `compose.registry-auth.yml`. |
| When the registry is HTTPS | `REGISTRY_CA_FILE` | system store | CA bundle (or the self-signed certificate) for `REGISTRY_URL`. Verification never turns off. |
| When the UI serves HTTPS | `UI_TLS_CERT`, `UI_TLS_KEY` | empty | Certificate and key for the UI listener, TLS 1.2+. |
| When PyPI is on | `PYPI_INDEX_URL` | none | The index pip is given: `https://<gitlab>/api/v4/groups/<id or path>/-/packages/pypi/simple` or `.../projects/<id or path>/packages/pypi/simple`. |
| When PyPI is on | `secrets/gitlab_token` | none | A personal, group or project access token with `read_api`, never sent to the browser. A deploy token does not work: GitLab answers it 401 on the packages API. Leave the file empty for a public index. |
| To delete Python packages | `secrets/gitlab_delete_token` | none | A second token, with the `api` scope and the Maintainer role on the index's projects. Never the read token. Without it, delete is hidden and refused. See `compose.pypi-delete.yml`. |
| Optional | `UI_PYPI_PUBLIC_URL` | base of `PYPI_INDEX_URL` | The GitLab address pip users type, when it differs. |
| Optional | `UI_PYPI_PUBLIC` | `false` | Behind `compose.oidc.yml`, PyPI needs a login unless this is `true`. |

## Minimum configuration

`.env`:

```sh
UI_IMAGE=ghcr.io/newen-systems/registry-lite-ui:0.2.20
UI_REGISTRY_HOST=registry.example.internal:5000
```

## Usage

```sh
docker compose up -d   # registry on :5000 as before, UI on http://localhost:8080
```

`compose.yml` is the base. Each feature (login, HTTPS, PyPI) is a separate file in [Overrides](#overrides) that you add to it with another `-f`, rather than one full file per mix of features. Compose merges the files in order: a later file adds to the services of the earlier ones and replaces any value they both set.

```sh
# registry, UI and an OIDC login
docker compose -f compose.yml -f compose.oidc.yml up -d
# the same over HTTPS, with the PyPI source
docker compose -f compose.yml -f compose.oidc.yml -f compose.oidc-tls.yml -f compose.pypi.yml up -d
# what the merged files add up to
docker compose -f compose.yml -f compose.oidc.yml config
```

- Give the same `-f` list to every command (`up`, `down`, `logs`, `ps`). A command with fewer files sees a different set of services.
- `podman-compose` takes the same flags. Use 1.2 or newer, as the overrides use `!reset`.

### Under systemd

A unit that starts the stack at boot with podman-compose. The `-f` list is the one you would type by hand.

```ini
# /etc/systemd/system/container-registry.service
[Unit]
Description=Registry and registry-lite-ui
Wants=network-online.target
After=network-online.target

[Service]
WorkingDirectory=/opt/registry-lite-ui
ExecStart=/usr/bin/podman-compose -f compose.yml -f compose.oidc.yml -f compose.oidc-tls.yml up
ExecStop=/usr/bin/podman-compose -f compose.yml -f compose.oidc.yml -f compose.oidc-tls.yml down
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

`systemctl daemon-reload && systemctl enable --now container-registry`. `up` without `-d` stays in the foreground, so systemd sees the stack stop and restarts it.

## Image

| | |
|---|---|
| Reference | `ghcr.io/newen-systems/registry-lite-ui` |
| Base | `cgr.dev/chainguard/python:latest` (Wolfi, current Python 3, no shell or package manager), pinned by digest in `Containerfile`, stdlib only. The build stage uses `:latest-dev` only to set file modes. |
| Platforms | linux/amd64, linux/arm64 |
| User | Starts as root and drops to `PUID`:`PGID` (default 65534:65534) at the start, read-only root filesystem, no capabilities. The image has no shell: run checks with `python -c`, as the HEALTHCHECK does. `PUID=0 PGID=0` keeps it as root. Setting `user: "UID:GID"` in compose also works and skips the drop (mount `UI_STATE_DIR` so that uid can write it). |

## Tags

A release is `X.Y.Z`, `X.Y`, `X` and `latest`; main is `edge`; every build is `sha-<first 7 hex of the commit>`. Those are the only tags. The amd64 and arm64 images are pushed by digest with no tag and are reached through the multi-arch manifest list, so no tag besides a release parses as a version. Tags `<full sha>`, `<full sha>-amd64` and `<full sha>-arm64` from builds before 0.2.26 stay on ghcr.io, because the releases of that time use those images. Pin `UI_IMAGE` to `X.Y.Z` or a digest, and Renovate finds new releases. `.gitlab-ci.yml` publishes the same tags to a GitLab copy of this repository, built for one platform: the runner's, or `BUILD_PLATFORM` (for example `linux/amd64`). A release is a pushed tag that matches `VERSION`. Every change that bumps `VERSION` is released:

1. Merge the release pull request and wait for the main build to pass.
2. Tag the merge commit with an annotated tag and push it: `git tag -a vX.Y.Z -m "registry-lite-ui X.Y.Z" <merge commit> && git push origin vX.Y.Z`.
3. Wait for the tag build, then check that the GitHub Release `X.Y.Z` exists: `gh release view vX.Y.Z`.

A `VERSION` bump without a tag is never published.

`RELEASE_NOTES.md` has a `## Changes in X.Y.Z` section for every release, with its entries under `### New Features`, `### Bug Fixes` and `### Chores` in that order (an empty heading is left out). Each entry is one line that ends with a link to its commit or pull request. The GitHub Release body is that section only, a link to the changes since the previous release, and the image digests. A build fails when `VERSION` has no section.

## Ports and volumes

- UI on 8080, the registry on 5000. The UI is never on the push or pull path: stop it and clients carry on.
- `ui-state` at `/state` holds `state.json`, the Recent history. The UI creates `UI_STATE_DIR` at start if it does not exist, owned by the uid it runs as, so history survives a restart. Mount a volume to keep it when the container is removed or the root filesystem is read-only, which the compose files do. Because a freshly created volume is owned by root, the compose files mount it at `/state` and set `UI_STATE_DIR=/state/data`, a sub-path the UI creates and owns, so no host-side chown is needed. If `UI_STATE_DIR` already exists but the run uid cannot write it, history is kept in memory only, with a log line saying so. `UI_STATE_DIR=` (empty) keeps history in memory only on purpose.
- `registry-data` holds the images. `registry-init` gives it to uid 65534 once, as the registry runs as 65534 too. `compose.yml` also mounts it read-only into the UI at `/registry`, for layer push times and tag history. `compose.ui.yml` explains the same mount for a registry that runs elsewhere on the host. A registry on S3 or another driver has no files to read, so leave the variable empty.

## Overrides

Add each with `-f`, after `compose.yml` (or after `compose.ui.yml` for a registry that already runs elsewhere), as in [Usage](#usage).

| File | Adds | Set |
|---|---|---|
| `compose.ui.yml` | The UI alone, used in place of `compose.yml`. | `REGISTRY_URL`, and `CERTS_DIR`, `KEYS_DIR` for HTTPS. |
| `compose.pypi.yml` | The PyPI source: a second tree root and a type filter. | `PYPI_INDEX_URL`, `secrets/gitlab_token`. |
| `compose.pypi-delete.yml` | Deleting Python package versions, after `compose.pypi.yml`. | `secrets/gitlab_delete_token`. |
| `compose.oidc.yml` | oauth2-proxy in front. Reads stay anonymous, a login gates changes and PyPI. | `OIDC_ISSUER_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_COOKIE_SECRET`, `OIDC_REDIRECT_URL`, `OIDC_EMAIL_DOMAINS`, `UI_ALLOWED_HOSTS`, optional `OIDC_ALLOWED_GROUPS`. |
| `compose.ldap.yml` | dex with LDAP as the issuer, after `compose.oidc.yml`. | `LDAP_BIND_PW`, `DEX_HOST`, `TLS_CERT`, `DEX_TLS_KEY`; edit `auth/dex-ldap.yaml`. |
| `compose.basic.yml` | nginx basic auth in front of everything. | `auth/htpasswd` (`htpasswd -B -c auth/htpasswd admin`), `UI_ALLOWED_HOSTS`. |
| `compose.tls.yml` | HTTPS for the registry and the UI from one certificate. | `REGISTRY_HOST`, `TLS_CERT`, `TLS_KEY`, `UI_TLS_KEY`. |
| `compose.oidc-tls.yml`, `compose.basic-tls.yml` | HTTPS on the proxy instead of the UI. | `TLS_CERT`, `PROXY_TLS_KEY`. |
| `compose.registry-auth.yml` | The UI's credentials for a registry with basic auth. | `REGISTRY_USER`, `secrets/registry_password`. |

## Preconditions

- Files the containers read (keys, certificates, `secrets/*`, a host `/data/registry`) belong to uid 65534: `chown -R 65534:65534 <dirs>`, or `podman unshare chown` for rootless podman. Mount shared directories with `:z` under SELinux.
- **`Permission denied` (errno 13) on `/var/lib/registry`.** The registry runs as uid 65534 (`compose.yml` sets `user: "65534:65534"`), so its storage must be owned by, or readable to, that uid. `registry-init` does this once for the named `registry-data` volume. A host bind mount (for example `/data/registry:/var/lib/registry`) is not chowned for you: run `chown -R 65534:65534 /data/registry` (or `podman unshare chown` when rootless) before starting. The UI, which also reads that storage read-only, reports the same problem in its `storage probe:` log lines at start (`NOT READABLE`, followed by `errno 13 ... chown -R <uid>:<uid> ...`), so those lines name the directory and the fix.
- **The UI gets `errno 13` on a storage directory owned `root:root` mode 750.** A common setup mounts the registry's data (for example a host `/data/registry/data`, `root:root`, `0750`) read-only into the UI. The image's default uid 65534 is neither the owner nor in the group, so the probe logs `errno 13`. Pick one, no chown needed: set `PUID=0 PGID=0` so the UI stays root and reads it; or, if the directory's group has read and execute (the `0750` group bits), set `PGID` to that group's gid (and leave `PUID` at the default or set it to a uid that may read) so the UI runs in the group that can read. Use `PUID=0 PGID=0` when only the owner `root` can read (for example mode `0700`, or `0750` with a group the UI is not in).
- **`Permission denied` when the UI shares the registry's storage on an SELinux host (RHEL, Fedora, CentOS).** Here `errno 13` is the SELinux label, not the uid, and `chown` does not fix it. A bind mount tagged `:Z` (uppercase) relabels the storage with a private per-container category, so only the registry can read it and the UI is denied. Mount the shared storage `:z` (lowercase) on both the registry and the UI so they share one label: the registry read-write (`:z`), the UI read-only (`:ro,z`). The named `registry-data` volume in `compose.yml` already carries a shared label, so it needs no suffix; only a host bind mount does. If the UI is still denied after the uid and `:z` are correct, look for an SELinux or fapolicyd denial: `ausearch -m AVC -ts recent` shows SELinux AVCs, and `fapolicyd` (file access policy daemon) can block a reader the registry's own policy allows. Add the mount to fapolicyd's allow rules, or run the registry and the UI under the same policy, so both services reach the share instead of only the registry.
- The overrides add to the service named `registry-lite-ui`. Renaming that service leaves the override as a second service without an image, and compose refuses to start (`has neither an image nor a build context`). To name the container, keep the service and set `container_name` in your own override file.
- The OIDC issuer sends `email` with `email_verified` true, and a `groups` claim when `OIDC_ALLOWED_GROUPS` is set.
- The PyPI token's user can read the group or project, or the index is public and the token file is empty.

## Keycloak

`compose.oidc.yml` works with Keycloak as the issuer. In the realm:

1. Create an OpenID Connect client with Client authentication on, Standard flow on and Direct access grants off. Set PKCE to S256 (Advanced, Proof Key for Code Exchange).
2. Set Valid redirect URIs to `https://<ui host>/oauth2/callback`, Web origins to `https://<ui host>` and Valid post logout redirect URIs to `https://<ui host>/*`.
3. In `.env`, set `OIDC_ISSUER_URL=https://<keycloak host>/realms/<realm>`, `OIDC_CLIENT_ID` to the client ID, `OIDC_CLIENT_SECRET` from the client's Credentials tab, and `OIDC_REDIRECT_URL` to the redirect URI above.
4. To admit only one group, set `OIDC_ALLOWED_GROUPS` to the group name, without a leading `/`. oauth2-proxy then asks for a `groups` scope, which Keycloak does not have by default, and the login fails with `invalid_scope`. Create a client scope named `groups` (Client scopes, Create, Include in token scope on). Give it a Group Membership mapper with Token claim name `groups` and Full group path off. Add the scope to the client as Default.

- Users imported from LDAP or FreeIPA arrive with `email_verified` false, and oauth2-proxy refuses them after a good Keycloak login. If the directory vouches for its addresses, add a hardcoded-attribute mapper to the user federation that sets `emailVerified` to `true`.
- Test with a directory account in the allowed group. A local account made in the admin console has a verified email and skips the federation, so it can log in while directory users cannot.
- Group membership is checked at login. Removing someone from the group takes effect when their session cookie expires, after 7 days by default (`OAUTH2_PROXY_COOKIE_EXPIRE` in your own override shortens it).

## Behaviour

- **Recent** is when the UI saw a change: the registry API has no push times. Tags already there when the UI first walks the registry are listed with a time taken from the tag's file time in the registry storage (`UI_REGISTRY_STORAGE_MOUNT`, shown as "storage time") or, without the mount, the image's build time from its config (shown as "build time", the push may be later), and left out if neither is known. A start that loads a saved history adds none. The newest 100 events are kept whatever their age (`UI_MAX_EVENT_DAYS` prunes only beyond that), so Recent is not empty on a registry of old images. Without a writable `/state` the history is rebuilt this way at every start, and a banner says so. PyPI upload times come from GitLab.
- **Helm filter.** Once the poller has read a Helm chart, the funnel beside the sidebar's Filter offers Helm charts (only the repositories that hold charts, in the tree, the lists and Recent) and Containers (all the others). A repository with both charts and images counts as a chart repository.
- **Copy** mounts blobs and writes the original manifest bytes, so the digest does not change. **Move** is copy, check, then delete. The tree shows a repository with a stacked icon and a path that is only a parent (`team` in `team/app`) as a folder. Picking a folder in the destination picker puts the source name inside it. `library/` is an ordinary name here: only Docker Hub maps `alpine` to `library/alpine`, so on this registry `alpine` and `library/alpine` are two repositories.
- **Index and platform digests.** A multi-arch image has an index digest, which a pull by tag resolves to and Renovate pins, and one digest per platform. The tag page labels the digest as an index digest, a manifest digest (a tag that holds one platform and no index) or a platform digest, and the Platforms table lists each platform digest. A mirror that copies one platform of a multi-arch source stores that platform's digest, so the digest here differs from the one in the Renovate merge request for the same image.
- **Tag history.** With `UI_REGISTRY_STORAGE_MOUNT`, a tag page lists every digest the tag has pointed at, newest first, from the registry's own tag index: when the tag took it, and whether it is current, still pullable by digest or deleted. A rebuilt image pushed under the same tag shows here as a new row.
- **Tag push times.** The tag list's Pushed column is when a walk saw the tag take its digest. A tag already there when the UI first walks the registry takes its tag link's file time from `UI_REGISTRY_STORAGE_MOUNT`, and stays blank when that cannot be read: the UI start time is not a push time.
- **Layer push times.** With `UI_REGISTRY_STORAGE_MOUNT`, the Layers table has a Pushed column: when the registry first stored each layer, from its file time. A layer mounted from another repository keeps its first push, so an old shared base stands out from the layers of the latest build. Every Layers column sorts.
- **Last used.** With `UI_REGISTRY_STORAGE_MOUNT`, the tag list, tag page and Layers table show when a layer file was last used, and which timestamp that came from: `atime` when it is newer than the modification time, else `mtime`, else `created` where the platform has a birth time. A tag's value is its newest layer. Manifest and config files are left out, because the UI reads them itself. The access time only moves on a host mount with `relatime` or `strictatime`. Under `noatime` it is frozen, every value reads `mtime` and means the push time. Values are as of the last usage scan.
- **Storage.** The Storage view (the row under Recent, or the disk pill) answers "what do I delete". A scan every `UI_USAGE_INTERVAL` seconds, and within a minute of a push or delete, adds up the manifests of every tag, images, Helm charts and other OCI artifacts alike, (read from the storage mount, else over the registry API, once per digest) and shows a disk map and a table by folder, repository and tag, following every path segment (`org/team-a/api` is under `org` and `team-a`). The map shows one folder level at a time and the table expands at every level. A layer that several tags use counts once, in a "shared" strip at the lowest level that holds all of them, so a node's size is what only it holds ("Unique size", with a layer shared by several items in a block named for what shares it, at the lowest folder that holds them all, which lists the items that use it when clicked) and "Shared size" is what it also shares. Tags on one digest are one row, named by its tags. Blocks are sized by Total (every byte they use, shared layers included, so blocks add up to more than the disk holds) or, with the Size by control, by Frees (the bytes only they hold), and are coloured by the oldest tag under them. Up in the breadcrumb and the browser Back button step one level. The Storage tab of a repository lists its tags by last use with a Frees column (bytes only that image holds), and its selection bar adds up what garbage collection frees for the whole selection, counting a layer once every image that uses it is selected (shift-click the tag checkboxes to select a range). A folder has its own Storage tab too, the same map and table scoped to the folder, with a link to the full Storage view for shared layers and growth. Space returns only after garbage collection. Each scan also adds a point to the state file (kept 90 days, hourly for 7 days, then daily) that gives the growth card. The disk pill is `statvfs` of `UI_REGISTRY_STORAGE_MOUNT`.
- **Where ages come from.** A tag's last-used age is the newest access time of the layer files only that image holds, so a base layer other images pull does not make it look used (an image with no layer of its own uses all of them). The manifest and config files are left out, because the UI reads them itself. On a local disk the access time moves only under `relatime` or `strictatime` and is frozen under `noatime`. On NFS the server sets it (on ONTAP the volume option `atime-update`, and clients and the page cache can hide reads from it), so it is approximate and can lag. Each scan checks whether any layer has an access time newer than its modification time. If none has, the UI labels every age "push time (access time not recorded)" instead of "last pulled". Without the mount there are no ages, and the map is uncoloured.
- **Shared digests.** Tags on one digest are joined by a line when they are next to each other in the list, and marked with a dot when they are not. Hovering a marked row highlights every tag on its digest, and the dot's tooltip lists them.
- **Pin deploys by digest.** A tag can move: a rebuilt `nginx:1.38.1` is a new digest under the same tag. Deploy `image:tag@sha256:<index digest>` (the Pinned tag value on a tag page) so a deployment only changes when its pin changes, and let Renovate raise the digest update. The tag history shows what an old pin pointed at.
- **Bin.** With `UI_BIN_DAYS` above 0, Delete, Delete selected and the source of a Move first record each tag that goes (repository, tag, digest, media type, size and the manifest bytes, with the child manifests of an index) in the state file. The Bin page (header) lists them. **Restore** checks every layer of the image with a HEAD, then pushes the stored manifests back, children first and the tag last, so the digest is unchanged. It fails, changing nothing, when garbage collection has already removed a layer, or when the tag now points at another digest. **Delete forever** and **Empty bin** only forget the entries. An entry also goes when it is older than `UI_BIN_DAYS`. A tag in the Bin has its tag and manifest gone from the registry already, but its layers stay on disk until garbage collection runs, which knows nothing of the Bin. The order is: move tags to the Bin, empty it once nothing there needs restoring, then run garbage collection. Emptying the Bin frees nothing by itself, and garbage collection run while entries are in the Bin frees their layers too, after which Restore fails for them. A restored tag keeps its old change time (its place in the lists) and shows as "restored" in Recent changes. The Bin has checkboxes with shift-click range select for Restore selected and Delete forever. The state file keeps at most 1000 entries and 3 MiB of manifests, the oldest entries going first. An index with a platform manifest the registry cannot return is deleted without an entry, since it could not be restored. `UI_READONLY` and a missing login hide and refuse the bin actions.
- **Delete** is by digest, so every tag on that digest goes, and the dialog lists them. A digest that a tagged index uses as a platform is refused (409).
- **Delete selected** deletes up to 100 tags of one repository at once: tick them in the tag list (the header box ticks every row shown), then confirm. Each digest goes through the single delete with its checks, an index before its own children. Only the ticked tags go: a tag you did not tick keeps its digest, and the dialog names those tags. registry:3 removes a tag by name. registry:2 deletes by digest only, so there the digest is deleted and its manifest put straight back under the unticked tags, which are missing for that moment (the Bin holds them until they are back). The result lists each tag as deleted, skipped (already gone) or failed with the reason. Shift-click selects every row shown between the last one clicked and this one, and a click on a row outside its links ticks it too. Read-only mode and a missing login hide the checkboxes, and the API refuses the call as it does a single delete.
- **Sort.** Settings has one order for repositories and folders (Name by default), one for tags (Recent push by default, or Version) and one for Python packages (Name by default). A push is when the poller saw the tag take its digest, so it is accurate to one walk of the registry, and tags that were there before the UI first walked share its start time.
- **Delete Python packages** with `compose.pypi-delete.yml`: tick versions in a package's list, then confirm. Each version goes from every project that holds it, up to 100 uploads at once, through the GitLab packages API with the delete token. The result lists each upload as deleted, skipped (already gone) or failed with the reason.
- **Notify on push.** Settings, Live updates: a desktop notification for each push while the window is not in focus. Click it to open the tag. Needs HTTPS or localhost, and the page open in a tab.
- **Refresh pie.** The small circle beside "live, checked" runs down to the next walk of the registry: `UI_POLL_INTERVAL`, the burst during a push, or the back-off while the registry fails. While the live stream is down it runs down to the next fallback poll set in Settings. With reduced motion it moves in one-second steps.
- **Garbage collection** is not run by the UI. Help shows the commands, for a registry container of its own (stopped) or a compose service (running, with no pushes). Never add `--delete-untagged`: it breaks multi-arch images in registry 2.8. The Storage view's **Garbage collection frees now** card is what it would delete: the bytes of blob files no manifest still in the storage uses, tagged or not (a deleted manifest, the Bin's included, and anything left loose), from the storage mount. **Kept by untagged images** (shown when there are any) is what older images a tag was pushed over hold: their manifests stay in the registry untagged, so garbage collection keeps their layers. Each repository's Storage tab lists them under **Untagged images**, to delete by digest (into the Bin when it is on): a platform image an index there lists is never offered alone, and the server checks each digest again and keeps one a tag points at now.
- **Empty repositories** stay in the catalog, because the registry API cannot delete them. The UI hides them unless Settings shows them.
- **PyPI** versions sort by PEP 440. A version held by several projects lists each copy with its files, SHA-256, Requires-Python and wheel platforms. Commands come for pip or uv on Linux/macOS or Windows, and leave out the token while GitLab serves the index anonymously.
- **Auth.** CSRF token, JSON-only POST and an `Origin` check on every change. Behind `compose.oidc.yml`, the UI answers `/api/pypi/*` with 401 without a user, and the proxy strips a forged `X-Forwarded-Email`.
- **Self-healing.** Pollers back off while the registry or GitLab is down. `/healthz` turns 503 when a poller stalls, and a watchdog exits so `restart: unless-stopped` brings the UI back. Logs go to stdout, one line per request.

## Out of scope

- Uploading Python packages, and changing anything in GitLab other than deleting package versions.
- Running garbage collection, and token-auth registries.
- Per-user permissions and an audit log beyond the access log.

## Expected result

The UI on `http://localhost:8080` lists the registry's repositories:

```sh
curl -fs localhost:8080/healthz && curl -s localhost:8080/api/repos
```
