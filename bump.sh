#!/bin/sh
# перед каждой публикацией: новая метка версии, чтобы телефоны подтянули обновление
v=$(date -u +%Y%m%d%H%M%S)
sed -i "s/const BUILD='[0-9]*'/const BUILD='$v'/" index.html && echo "BUILD=$v"
