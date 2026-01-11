# LiveKit Configuration Guide

Complete setup guide for configuring LiveKit with SIP, Docker, and Twilio integration.

## Prerequisites

- Docker installed on your system

## Step 1: Create Four Domains

Set up the following domains pointing to your server:

1. **LiveKit Server Domain** - Main LiveKit server endpoint
2. **TURN Domain** - For TURN server functionality
3. **Ingress Domain** - For ingress handling
4. **WHIP Domain** - For WebRTC-HTTP ingestion protocol

## Step 2: Install Docker

Ensure Docker is installed and running on your system.

## Step 3: Generate LiveKit Configuration

Run the following commands to generate your LiveKit configuration:

```bash
docker pull livekit/generate
docker run --rm -it -v$PWD:/output livekit/generate
```

### Configuration Options

During the interactive setup, select the following options:

- **Components**: Both Egress and Ingress
- **Domains**:
  - LiveKit server domain
  - TURN domain
  - Ingress WHIP domain
- **SSL Certificate**: Let's Encrypt (no account required)
- **LiveKit Version**: Latest
- **External Redis**: No (bundle Redis)
- **Startup Script**: Cloud Init for Ubuntu

The generator will provide you with:
- API Key
- API Secret

**Save these credentials - you'll need them for the next steps.**

## Step 4: Create SIP Configuration

Create a new file named `sip.yaml` in the same directory as your `docker-compose.yaml`:

```yaml
# Required fields
api_key: PUT_API_KEY_HERE
api_secret: PUT_API_SECRET_HERE
ws_url: wss://PUT_LIVEKIT_SERVER_DOMAIN

redis:
  address: localhost:6379
  username: ""
  password: ""
  db: 0

# Logging (this build may still show INFO only; that's fine)
log_level: debug

# SIP signaling
sip_port: 5060

# RTP media
rtp_port: 10000-20000

use_external_ip: true

flood_protection:
  enabled: false
```

Replace the placeholder values with your actual configuration.

## Step 5: Update Docker Compose

Add the following service to your `docker-compose.yaml` file:

```yaml
services:
  sip:
    image: livekit/sip:latest
    command: --config /etc/sip.yaml
    restart: unless-stopped
    network_mode: "host"
    volumes:
      - ./sip.yaml:/etc/sip.yaml
```

## Step 6: Configure Caddy Reverse Proxy

Configure Caddy with all four domains for reverse proxy functionality.

## Step 7: Start Services

Start all services using Docker Compose:

```bash
docker compose up -d
```

Verify the SIP server is running:

```bash
docker ps
```
## Step 8: Create Environment Variables

Create a `.env` file in your project root with the following configuration:

```env
# LiveKit Configuration
LIVEKIT_URL=wss://PUT_LIVEKIT_SERVER_DOMAIN
LIVEKIT_API_KEY=LIVEKIT_API_KEY
LIVEKIT_API_SECRET=LIVEKIT_API_SECRET
```

## Step 9: Configure Twilio SIP Trunk

### Create Elastic SIP in Twilio

1. Log in to your Twilio console
2. Create an Elastic SIP trunk
3. Set termination URI (e.g., `my-livekit.pstn.twilio.com`)
4. Assign a phone number to the Elastic SIP
5. Create SIP credentials:
   - `auth_username`
   - `auth_password`

### Create Outbound Trunk Configuration

Create a file named `outbound_trunk.json` in your project root directory:

```json
{
  "trunk": {
    "name": "my_livekit",
    "address": "my-livekit.pstn.twilio.com",
    "numbers": [
      "+1xxxxxxxxxxx"
    ],
    "auth_username": "auth_username",
    "auth_password": "auth_password"
  }
}
```

Replace the placeholder values with your actual Twilio configuration.

### Register the Outbound Trunk

Run the following command to create the outbound trunk:

```bash
lk sip outbound create outbound_trunk.json
```

This command will return an **outbound trunk ID** - save this for the next step.

### Add trunk_id in Environment Variables

add the following in `.env` file:

```env
SIP_OUTBOUND_TRUNK_ID=SIP_OUTBOUND_TRUNK_ID
```

## Verification

After completing all steps:

1. Check that all Docker containers are running: `docker ps`
2. Verify SIP server is accessible on port 5060
3. Test connectivity to all four configured domains
4. Verify Twilio SIP trunk connectivity

## Project Structure

```
project-root/
├── docker-compose.yaml
├── sip.yaml
├── caddy.yaml
├── cloud_init.ubuntu.yaml
├── egress.yaml
├── ingress.yaml
├── livekit.yaml
├── redis.conf
└── .env
```