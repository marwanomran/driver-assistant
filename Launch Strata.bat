@echo off
title Qwen4-35B-A3B GSQ-RCO (Strata)

echo Starting Qwen4-35B-A3B GSQ-RCO-IQ3_XXS...
strata launch --preset "Qwen4-GSQ-IQ3_XXS"

if %errorlevel% neq 0 (
    echo.
    echo [ERROR] Strata exited with an error. Check the message above.
    pause
)
