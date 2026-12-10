# Discord VPS Bot Configuration
# Keep this file private. Never upload your bot token to GitHub.

BOT_TOKEN = "MTU3NTA0NDM3MzMwNDA0OTcyNA.GncMeP.45vLJZ-UbdD8MUBEFw4OWhqThajPbifRxzq3EM"

# Discord user IDs allowed to use /admin-vps-list
ADMIN_IDS = [
    1210291131301101618,
]

# ONE fixed resource allocation for EVERY user's VPS.
# Change these three values to change the allocation for all new VPS instances.
VPS_RESOURCES = {
    "ram_gb": 2,
    "cpu": 2,
    "disk_gb": 20,
}

# IMPORTANT:
# The current PRoot backend records/displays these allocations but does NOT enforce
# RAM/CPU limits or a hard disk quota. Real enforcement requires cgroups and
# filesystem quotas (or a container/VM backend configured with hard limits).
