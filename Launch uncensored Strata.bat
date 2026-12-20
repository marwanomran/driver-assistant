@echo off
title Qwen4-35B-A3B GSQ-RCO (Strata)

set "VECTOR_PATH=C:\Users\Marwa\.lmstudio\models\ISTA-DASLab\Qwen4-35B-A3B-GSQ-RCO-GGUF\Qwen4-35B-A3B-experimental-speed-projection.gguf"

if not exist "%VECTOR_PATH%" (
    echo [ERROR] Control vector file not found at:
    echo "%VECTOR_PATH%"
    pause
    exit /b 1
)

echo Starting Qwen4-35B-A3B GSQ-RCO-IQ3_XXS with Experimental Speed Projection...
strata launch --preset "Qwen4-GSQ-IQ3_XXS" ^
  --set "control-vector-scaled=%VECTOR_PATH%:1.0" ^
  --set "control-vector-layer-range=12 29" ^
  --set "cvec-mode=project"

if %errorlevel% neq 0 (
    echo.
    echo [ERROR] Strata exited with an error. Check the message above.
    pause
)
