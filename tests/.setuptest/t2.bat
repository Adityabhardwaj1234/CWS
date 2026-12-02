@echo off
setlocal EnableDelayedExpansion
set "DEFAULT=2"
set "PICK="
set /p PICK="    number, or a model id [%DEFAULT%]: "
for /f "delims=" %%P in ("%PICK%") do set "PICK=%%P"
echo GOT=[%PICK%]
