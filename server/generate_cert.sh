#!/bin/bash
# server/generate_cert.sh [server hostname or IP]
#
# Creates the server's certificate, private key and access tokens, and copies
# the files that clients and workers need. Running it again replaces them all,
# which locks out every machine still using the old copies.

set -euo pipefail

# Files created below are readable by the owner only.
umask 077

cd "$(dirname "${BASH_SOURCE[0]}")"

SERVER_ADDRESS="${1:-}"
if [ -z "$SERVER_ADDRESS" ]; then
    read -r -p "Server hostname or IP address (default: 127.0.0.1): " SERVER_ADDRESS
    SERVER_ADDRESS="${SERVER_ADDRESS:-127.0.0.1}"
fi

if [[ ! "$SERVER_ADDRESS" =~ ^[A-Za-z0-9.:-]+$ ]]; then
    echo "[ERROR] Not a hostname or IP address: $SERVER_ADDRESS" >&2
    exit 1
fi

if [[ "$SERVER_ADDRESS" =~ ^[0-9.]+$ || "$SERVER_ADDRESS" == *:* ]]; then
    SAN="IP:$SERVER_ADDRESS"
else
    SAN="DNS:$SERVER_ADDRESS"
fi

# MSYS_NO_PATHCONV stops Git Bash on Windows rewriting "/C=IN" as a file path.
MSYS_NO_PATHCONV=1 openssl req -x509 -newkey rsa:4096 -nodes \
    -keyout key.pem \
    -out cert.pem \
    -days 365 \
    -subj "/C=IN/ST=Karnataka/L=Bengaluru/O=JobQueue/OU=Distributed Systems/CN=$SERVER_ADDRESS" \
    -addext "subjectAltName=$SAN,DNS:localhost,IP:127.0.0.1" 2>/dev/null

openssl rand -hex 32 > client.token
openssl rand -hex 32 > worker.token
openssl rand -hex 32 > monitor.token

cp cert.pem client.token ../client/
cp cert.pem worker.token ../worker/
cp cert.pem client.token monitor.token ../dashboard/

echo "Created in server/ (never commit these or send them by chat or email):"
echo "  key.pem       private key, stays on the server"
echo "  client.token  lets a client submit jobs and read results"
echo "  worker.token  lets a worker take jobs and report results"
echo "  monitor.token lets the dashboard read jobs and workers"
echo "  cert.pem      public certificate"
echo ""
echo "client/, worker/ and dashboard/ on this machine already have their copies."
echo "On other machines, copy cert.pem and client.token into client/,"
echo "or cert.pem and worker.token into worker/."
echo ""
openssl x509 -in cert.pem -noout -subject -enddate
