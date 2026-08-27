#!/bin/bash
count=$1
for i in $(seq $count); do
    ./readTsky
    sleep 1
done
