from typing import Literal

SLACK_WEBHOOK_BLOCK_NAME = "watchdog"
SLACK_API_TOKEN_BLOCK_NAME = "watchdog"
SLACK_CHANNEL_BLOCK_NAME = "watchdog-channel"
SLACK_ONCALL_VARIABLE_NAME = "oncall-person"
SLACK_NOTIFICATIONS_ENABLED_VARIABLE_NAME = "slack-notifications-enabled"
# Server-wide switches for BIDS sidecar JSON next to archived OCT tiles.
BIDS_SIDECARS_ENABLED_VARIABLE_NAME = "bids-sidecars-enabled"  # default false
BIDS_SIDECARS_DANDI_UPLOAD_VARIABLE_NAME = "bids-sidecars-dandi-upload-enabled"  # default true

DANDI_API_TOKEN_BLOCK_NAME = "dandi-api-key"
LINC_API_TOKEN_BLOCK_NAME = "linc-api-key"

DANDI_INSTANCE = Literal["dandi", "linc"]
