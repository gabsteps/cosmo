# Modelos do rosto (F4.1)

Fora do git (o SFace tem 37 MB). O `scripts/fetch_models.sh` baixa e
confere os dois (junto com o Vosk e o Piper). À mão, do opencv_zoo:

```sh
cd cosmo/models/faces
curl -L -O https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx
curl -L -O https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx
sha256sum *.onnx
```

SHA-256 esperados:

- `face_detection_yunet_2023mar.onnx` (227 KB): `8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4`
- `face_recognition_sface_2021dec.onnx` (37 MB): `0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79`

Use o `2023mar` do YuNet (entrada fixa, funciona no OpenCV 4.x); o
`2026may` é para o OpenCV 5. Sem o YuNet a detecção volta ao Haar; sem o
SFace o reconhecimento fica desligado (a presença continua).
