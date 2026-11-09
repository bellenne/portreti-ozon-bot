#!/bin/sh
# Обновление на сервере: sudo sh /opt/portreti/deploy/update.sh
set -e
cd /opt/portreti
sudo -u portreti git pull --ff-only
sudo -u portreti .venv/bin/pip install -q -r requirements.txt
systemctl restart portreti
systemctl --no-pager status portreti | head -5
