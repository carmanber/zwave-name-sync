# Z-Wave Name Sync

## Overview

Managing a Z-Wave network often requires using **Z-Wave JS UI** to inspect the **control panel**, **node statistics**, and especially the **network graph** used to understand routing and mesh topology.

However, Z-Wave JS UI usually displays nodes using only their **node IDs**, which makes it difficult to quickly identify devices in the network graph or control panel.

This script solves that problem by automatically synchronizing:

- **Device name**
- **Device location (room/area)**

from **Home Assistant** into **Z-Wave JS UI**.

The script reads the **device registry** and **area registry** from Home Assistant and updates the `nodes.json` file used by **Z-Wave JS UI** so that nodes appear with human-readable names and locations.

Example result inside Z-Wave JS UI:

`Node 11 → Lumiere-Bureau``Location → Bureau`
Instead of:

`Node 11`
This makes it much easier to:

- understand the **Z-Wave network graph**
- analyze **routing paths**
- debug **mesh issues**
- identify nodes in the **control panel**

The script performs a **safe merge update** of the Z-Wave configuration without overwriting the entire configuration file.

---

# How the Script Works

The script performs the following steps:

1. Connects to the **Home Assistant WebSocket API**
2. Reads:
   - device registry
   - area registry
   - entity registry
3. Filters devices belonging to the **Z-Wave JS integration**
4. Extracts the **node_id** associated with each device
5. Builds a mapping:

`node_id → name + location`
6. Reads the existing Z-Wave JS UI file:

`/usr/src/app/store/nodes.json`
7. Creates a **backup of the current file**
8. Merges the new information into the existing configuration
9. Updates only the fields:

`name``loc`
10. Writes the new file back into the container
11. Restarts the Z-Wave JS UI container **only if changes were detected**

All other metadata inside `nodes.json` is preserved.

---

# Requirements

The script must run on a host that has access to:

- Docker
- the Z-Wave JS UI container
- Home Assistant API

Required components:

- Python 3
- Docker CLI
- Home Assistant Long-Lived Token
- Python module:

`websocket-client`
Install the dependency:

`pip install websocket-client`

---

# Installation

Clone or copy the project into a directory on the host running Docker.

Example location:

`/opt/zwave-name-sync`
Example structure:

```text
/opt/zwave-name-sync
├── zwave_name_sync.py
├── run.sh
├── .env
├── backup/
└── README.md
```

`mkdir -p /opt/zwave-name-sync/backup`

---

# Configuration

Configuration is handled through environment variables stored in a `.env` file.

Create:

`/opt/zwave-name-sync/.env`
Example configuration:

`HA_URL=http://homeassistant.local:8123
HA_TOKEN=YOUR_LONG_LIVED_TOKEN
ZWAVE_CONTAINER=zwave-js-ui
BACKUP_DIR=/opt/zwave-name-sync/backupBACKUP_KEEP=10
VERIFY_SSL=trueDRY_RUN=false`

---

# Configuration Parameters

### HA_URL

URL of your Home Assistant instance.

Examples:

http://homeassistant.local:8123
or

https://homeassistant.example.com

---

### HA_TOKEN

A **Home Assistant Long-Lived Access Token** used to authenticate with the WebSocket API.

To generate one:

1. Open Home Assistant
2. Go to your **user profile**
3. Scroll to **Long-Lived Access Tokens**
4. Create a new token

Example:

HA_TOKEN=eyJ...
⚠ This token provides API access to Home Assistant and should never be committed to Git.

---

### ZWAVE_CONTAINER

Name of the Docker container running **Z-Wave JS UI**.

Default:

`zwave-js-ui`

---

### BACKUP_DIR

Directory where `nodes.json` backups are stored.

Example:

`/opt/zwave-name-sync/backup`

---

### BACKUP_KEEP

Maximum number of backups to keep.

Older backups are automatically removed.

Example:

`BACKUP_KEEP=10`

---

### VERIFY_SSL

Enable or disable SSL certificate verification when connecting to Home Assistant.

Values:

`true``false`

---

### DRY_RUN

When enabled, the script runs in **simulation mode**.

In this mode it:

- connects to Home Assistant
- parses all devices
- generates the new configuration
- prints the result

But **does not modify nodes.json and does not restart the container**.

`DRY_RUN=true`

---

# Running the Script

Example `run.sh` script:

`#!/bin/bash
cd /opt/zwave-name-sync
set -asource .envset +a
python3 zwave_name_sync.py`
Make it executable:

`chmod +x run.sh`
Run manually:

`./run.sh`

---

# Backup System

Before modifying `nodes.json`, the script **always creates a backup**.

If the backup fails for any reason, the script **stops immediately** and **no modification is applied**.

Backups are stored in:

`/opt/zwave-name-sync/backup`
Backup filenames follow the format:

`nodes-YYYYMMDD-HHMMSS-HASH.json`
Example:

`nodes-20260314-192013-3a2112043624.json`
The hash allows identifying exactly which version of the configuration was backed up.

Old backups are automatically deleted when exceeding the `BACKUP_KEEP` limit.

Example:

`BACKUP_KEEP=10`

---

# Restoring a Backup

To restore a previous configuration:

### 1. List available backups

`ls /opt/zwave-name-sync/backup`
Example:

`nodes-20260314-192013-3a2112043624.json`

---

### 2. Copy the backup into the Z-Wave container

`docker cp /opt/zwave-name-sync/backup/nodes-20260314-192013-3a2112043624.jsonzwave-js-ui:/usr/src/app/store/nodes.json`

---

### 3. Restart Z-Wave JS UI

`docker restart zwave-js-ui`
The restored configuration will now be used by Z-Wave JS UI.

---

# Recommended Usage

Running the script once per day is usually sufficient.

Example cron job:

`0 3 * * * /opt/zwave-name-sync/run.sh >> /opt/zwave-name-sync/zwave-name-sync.log 2>&1`
This keeps node names and locations synchronized automatically while avoiding unnecessary updates.

---

# Safety Notes

The script is designed to be safe:

- It **never overwrites the full configuration blindly**
- It **creates a backup before every modification**
- It **updates only name and location fields**
- It **restarts the container only when changes are detected**

Nevertheless, it is recommended to:

- run with `DRY_RUN=true` after modifying the script
- keep multiple backups
- verify the generated configuration before enabling automatic execution

---

# Result

After running the script, the Z-Wave JS UI interface will display:

- human-readable **device names**
- **room locations**

This greatly improves the readability of:

- the **Z-Wave network graph**
- the **control panel**
- debugging of **routing and mesh issues**

