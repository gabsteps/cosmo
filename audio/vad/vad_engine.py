from cosmo.core.config.settings_manager import config

from cosmo.core.logger.logger_manager import logger


class VADEngine:

    """
    VAD WebRTC (F4.4): quanto de um chunk do microfone tem voz.
    Sem o webrtcvad (ou com erro), speech_ratio devolve None e quem
    chama usa o RMS.
    """

    def __init__(
        self,
        aggressiveness: int | None = None,
        sample_rate: int | None = None
    ):

        if aggressiveness is None:

            aggressiveness = config.get(
                "audio",
                "vad_aggressiveness",
                default=2
            )

        # agressividade: 0 (leve) a 3 (rigoroso)
        self.aggressiveness = min(
            3,
            max(0, int(2 if aggressiveness is None else aggressiveness))
        )

        self.sample_rate = int(
            sample_rate
            or config.get("audio", "sample_rate")
            or 16000
        )

        # WebRTC só aceita: 10, 20 ou 30ms
        self.frame_ms = 30

        self.frame_size = int(self.sample_rate * self.frame_ms / 1000)

        self.frame_bytes = self.frame_size * 2

        self.error = None

        try:

            import webrtcvad

            self.vad = webrtcvad.Vad(
                self.aggressiveness
            )

        except Exception as error:

            self.vad = None

            self.error = error

            logger.warning(
                f"VAD WebRTC indisponível ({error!r}); fim da fala "
                f"pelo RMS"
            )

    @property
    def available(self) -> bool:

        return self.vad is not None

    def is_speech(self, audio_chunk: bytes) -> bool:

        """
        Retorna True se o frame contém voz.
        """

        if self.vad is None:
            return False

        try:
            return self.vad.is_speech(audio_chunk, self.sample_rate)

        except Exception:
            return False

    def speech_ratio(
        self,
        pcm: bytes
    ) -> float | None:

        """
        Fração dos quadros de 30 ms (int16 mono) com voz; a sobra
        no fim do chunk é ignorada. None se o VAD não está
        disponível, falhou ou o áudio é curto demais.
        """

        if self.vad is None or not pcm:
            return None

        frames = len(pcm) // self.frame_bytes

        if frames <= 0:
            return None

        try:

            voiced = sum(
                1
                for index in range(frames)
                if self.vad.is_speech(
                    pcm[
                        index * self.frame_bytes:
                        (index + 1) * self.frame_bytes
                    ],
                    self.sample_rate
                )
            )

        except Exception as error:

            self.error = error

            return None

        return voiced / frames


vad_engine = VADEngine()
