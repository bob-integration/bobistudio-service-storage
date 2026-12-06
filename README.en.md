# Storage — media storage for Bobi.Studio

*[Version française](README.md)*

The media storage infrastructure: node volumes, disks, network servers and per-project access. Service of [bobi.studio](https://github.com/bob-integration/bobistudio), mounted at `services/storage/`, set up in Settings → Storage.

## What it does

The service carries the infrastructure, not the work on media: that lives in the media library and in `media_manager`.

## Node volumes

Each node's media volume, with its usage and state.

## Disks

Each node's local disks: format (GPT, one ext4 partition), mount persistently without blocking boot if the disk is missing, unmount, set spin-down. Each volume gets a role: media, archive or data.

Destructive actions are guarded: a system disk, a mounted disk or a member of an LVM, RAID or encrypted volume is refused, and formatting asks you to type the disk's serial number.

## Network servers

An SMB or NFS connection (server, share, service account) is mounted **read-only** on the orchestrator, to browse without going through a node, and on the nodes that can run a media plugin. Mounts are checked and restored every minute.

## Folder access

An access grants **one folder** of a connection to **one project**, or to all. It is a manual step: on a third-party server nothing is created, you point to a folder that exists.

A container of the project sees its folders under `/mnt/ext`, through mounts set on the node: isolation does not depend on the plugin. A folder granted after a container started shows up without a restart.

Media are never played from the network: you browse there, and loading a file copies it locally.

## Requirements

`cifs-utils` and `nfs-common` on the orchestrator and on media nodes. The service offers to install them; it is an explicit step, never automatic.

## License

GNU GPL v3 or later — see `LICENSE`.
