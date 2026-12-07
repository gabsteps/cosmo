"""
Quem está na frente da câmera (F4.1).

A câmera contínua chama observe() a cada detecção de rosto. Para o maior
rosto (>= faces.min_face_px), o SFace gera o embedding e ele é comparado
com todos os embeddings de cada pessoa (maior cosseno ou média dos 3
maiores, faces.match):

- >= faces.threshold (0,42): é a pessoa ("certo");
- entre faces.maybe_threshold (0,30) e o limiar: "acho que é";
- abaixo: desconhecido.

Só confirma depois de faces.confirm_frames resultados iguais seguidos e
emite PERSON_RECOGNIZED quando a pessoa (ou a certeza) muda.

Desconhecido recorrente: com faces.provisional_min_samples amostras boas
e coerentes entre si (mesmo rosto), vira a pessoa provisória
"visitante N", com embeddings próprios. Quando ganha nome é promovida e
mantém o id (e o histórico). O nome nunca identifica ninguém: duas
pessoas com o mesmo nome continuam separadas (id, embeddings, memórias).

Cadastro (start_enrollment): coleta de 5 a 10 amostras boas (rosto
>= 80 px, nítido, poses um pouco diferentes) e grava na pessoa.

Só embeddings vão para o banco; nenhuma imagem é guardada e nada sai da
máquina. current_person_id() fica disponível para a memória por pessoa.
"""

import threading
import time

import numpy as np

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.events.event_types import (
    FACE_ENROLLMENT_FINISHED,
    PERSON_RECOGNIZED
)


CONFIDENCE_SURE = "certo"
CONFIDENCE_MAYBE = "acho"

SOURCE_RECOGNITION = "reconhecimento"
SOURCE_ENROLLMENT = "cadastro"
SOURCE_VISITOR = "novo_visitante"
SOURCE_NAMED = "nome"

DEFAULTS = {
    "recognition_enabled": True,
    "min_face_px": 80,
    "recognize_fps": 1.0,
    "threshold": 0.42,
    "maybe_threshold": 0.30,
    "confirm_frames": 2,
    # max | top3 (média dos 3 maiores; com menos de 3 amostras, o maior)
    "match": "top3",
    # Amostra "boa": nitidez do rosto alinhado (variância do Laplaciano)
    # e score do YuNet.
    "min_sharpness": 25.0,
    "min_detection_score": 0.85,
    "provisional_enabled": True,
    "provisional_min_samples": 4,
    "provisional_max_samples": 10,
    "max_provisional": 20,
    # Volta depois deste tempo sem ser visto = nova "aparição".
    "sighting_gap_seconds": 600.0,
    "enroll_samples": 8,
    "enroll_min_samples": 5,
    "enroll_timeout_seconds": 30.0,
    # Amostra nova do cadastro só se diferente das anteriores (pose).
    "enroll_dedup_similarity": 0.95,
    "max_samples_per_person": 20,
    "seen_write_seconds": 30.0,
}


def _settings(cfg: dict | None) -> dict:

    settings = dict(DEFAULTS)

    settings.update(
        cfg
        if cfg is not None
        else (config.get("faces", default={}) or {})
    )

    return settings


class FaceIdentity:

    def __init__(
        self,
        repo=None,
        embedder=None,
        cfg: dict | None = None,
        clock=time.time
    ):

        self.cfg = _settings(cfg)
        self._repo = repo
        self._embedder = embedder
        self.clock = clock
        self._lock = threading.RLock()

        self._gallery = None
        self._gallery_version = None

        self.current: dict | None = None
        self._streak_key = None
        self._streak = 0
        self._unknown: list = []
        self._last_recognition: float | None = None
        self._last_seen_write: dict[int, float] = {}
        self._outbox: list = []

        self.enrollment: dict | None = None
        self.last_enrollment: dict | None = None
        self.last_face: dict | None = None
        self.last_result: dict | None = None

        self.recognitions = 0
        self.avg_ms = 0.0
        self._warned = False

    # ---------------------------------------------------------
    # Dependências
    # ---------------------------------------------------------

    @property
    def repo(self):

        if self._repo is None:

            from cosmo.data.database.repositories.person_repository import (
                person_repository
            )

            self._repo = person_repository

        return self._repo

    @property
    def embedder(self):

        if self._embedder is None:

            from cosmo.vision.recognition.face_embedder import (
                face_embedder
            )

            self._embedder = face_embedder

        return self._embedder

    @property
    def enabled(self) -> bool:

        if not bool(self.cfg.get("recognition_enabled", True)):
            return False

        try:
            return bool(self.embedder.ready)

        except Exception:
            return False

    # ---------------------------------------------------------
    # Galeria
    # ---------------------------------------------------------

    def _load_gallery(self) -> dict:

        version = getattr(self.repo, "version", None)

        if self._gallery is None or version != self._gallery_version:

            persons, ids, matrix = self.repo.gallery()

            self._gallery = {
                "persons": {int(p["id"]): p for p in persons},
                "ids": ids,
                "matrix": matrix,
            }

            self._gallery_version = version

        return self._gallery

    def invalidate(self) -> None:

        with self._lock:
            self._gallery = None

    def _scores(
        self,
        vector
    ) -> dict[int, float]:

        """Similaridade de cada pessoa com o embedding."""

        gallery = self._load_gallery()
        ids = gallery["ids"]

        if ids.size == 0:
            return {}

        sims = gallery["matrix"] @ np.asarray(vector, dtype=np.float32)
        top3 = str(self.cfg["match"]).lower() == "top3"
        scores = {}

        for person_id in np.unique(ids):

            values = np.sort(sims[ids == person_id])[::-1]

            if top3 and values.size >= 3:
                score = float(values[:3].mean())

            else:
                score = float(values[0])

            scores[int(person_id)] = score

        return scores

    def match(
        self,
        vector
    ) -> tuple[int | None, float, str | None]:

        """(person_id, similaridade, certo|acho|None)."""

        scores = self._scores(vector)

        if not scores:
            return None, 0.0, None

        person_id = max(scores, key=scores.get)
        score = scores[person_id]

        if score >= float(self.cfg["threshold"]):
            return person_id, score, CONFIDENCE_SURE

        if score >= float(self.cfg["maybe_threshold"]):
            return person_id, score, CONFIDENCE_MAYBE

        return None, score, None

    # ---------------------------------------------------------
    # Observação (thread da câmera)
    # ---------------------------------------------------------

    def observe(
        self,
        frame,
        detection: dict | None,
        now: float | None = None
    ) -> list:

        """
        Um resultado de detecção. Devolve eventos [(nome, payload)].
        Bloqueante (SFace): roda na thread da câmera contínua.
        """

        now = self.clock() if now is None else now

        with self._lock:

            events = self.drain_events()

            events.extend(
                self._check_enrollment(now)
            )

            if frame is None or not detection or not self.enabled:
                return events

            face = self._pick_face(detection)

            if face is None:
                return events

            enrolling = self.enrollment is not None

            if not enrolling and self._last_recognition is not None:

                interval = 1.0 / max(float(self.cfg["recognize_fps"]), 0.01)

                if now - self._last_recognition < interval - 0.05:
                    return events

            self._last_recognition = now

        # SFace fora do lock: a fala ("esse sou eu") e a WebUI não
        # esperam os ~45 ms do embedding.
        started = time.perf_counter()

        try:
            result = self.embedder.embed(frame, face["landmarks"])

        except Exception as error:

            if not self._warned:

                self._warned = True

                logger.warning(
                    f"Reconhecimento facial: SFace falhou ({error})"
                )

            return events

        with self._lock:

            if result is None:
                return events

            vector, sharpness = result

            elapsed = (time.perf_counter() - started) * 1000.0
            self.recognitions += 1
            self.avg_ms = (
                elapsed if self.avg_ms == 0.0
                else self.avg_ms * 0.9 + elapsed * 0.1
            )

            good = (
                sharpness >= float(self.cfg["min_sharpness"])
                and float(face.get("confidence") or 0.0)
                >= float(self.cfg["min_detection_score"])
            )

            self.last_face = {
                "at": now,
                "vector": vector,
                "good": good,
                "width": face["width"],
            }

            if self.enrollment is not None:

                events.extend(
                    self._feed_enrollment(vector, sharpness, good, now)
                )

                return events

            person_id, score, level = self.match(vector)

            self.last_result = {
                "at": now,
                "person_id": person_id,
                "similarity": round(score, 3),
                "confidence": level,
                "sharpness": round(sharpness, 1),
                "width": face["width"],
            }

            key = person_id if level else "?"

            if key == self._streak_key:
                self._streak += 1

            else:
                self._streak_key = key
                self._streak = 1

            if self._streak < int(self.cfg["confirm_frames"]):
                return events

            if level:

                events.extend(
                    self._confirm(person_id, score, level, vector, good, now)
                )

            else:

                events.extend(
                    self._unknown_seen(vector, good, now)
                )

            return events

    def _pick_face(
        self,
        detection: dict
    ) -> dict | None:

        faces = [
            face
            for face in detection.get("faces") or ()
            if face.get("landmarks") is not None
        ]

        if not faces:
            return None

        face = max(faces, key=lambda item: item.get("width", 0))

        if face.get("width", 0) < int(self.cfg["min_face_px"]):
            return None

        return face

    def _event(
        self,
        person: dict,
        score: float,
        level: str,
        source: str,
        now: float
    ) -> tuple:

        return (
            PERSON_RECOGNIZED,
            {
                "at": now,
                "person_id": int(person["id"]),
                "name": person["name"],
                "provisional": bool(person.get("provisional")),
                "confidence": level,
                "similarity": round(float(score), 3),
                "source": source,
            }
        )

    def _set_current(
        self,
        person: dict,
        score: float,
        level: str,
        now: float
    ) -> None:

        self.current = {
            "person_id": int(person["id"]),
            "name": person["name"],
            "provisional": bool(person.get("provisional")),
            "confidence": level,
            "similarity": round(float(score), 3),
            "since": now,
            "last_at": now,
        }

    def _confirm(
        self,
        person_id: int,
        score: float,
        level: str,
        vector,
        good: bool,
        now: float
    ) -> list:

        person = self._load_gallery()["persons"].get(person_id)

        if person is None:
            return []

        # Pessoa conhecida na frente: o rosto desconhecido acumulado
        # não era outra pessoa.
        self._unknown.clear()

        current = self.current
        same = current is not None and current["person_id"] == person_id

        if same:

            current["last_at"] = now

            if score > current["similarity"]:
                current["similarity"] = round(score, 3)

        last_write = self._last_seen_write.get(person_id)

        if not same or last_write is None or (
            now - last_write >= float(self.cfg["seen_write_seconds"])
        ):

            last_seen = person.get("last_seen")

            new_sighting = not same and (
                last_seen is None
                or now - float(last_seen)
                >= float(self.cfg["sighting_gap_seconds"])
            )

            try:

                self.repo.seen(person_id, now, new_sighting=new_sighting)

                person["last_seen"] = now

                if new_sighting:
                    person["sightings"] = int(person.get("sightings") or 0) + 1

            except Exception as error:

                logger.debug(f"Pessoas: last_seen não gravado: {error}")

            self._last_seen_write[person_id] = now

        if (
            person.get("provisional")
            and level == CONFIDENCE_SURE
            and good
        ):
            self._grow_provisional(person_id, vector, now)

        # Muda a pessoa ou sobe de "acho" para "certo": evento. Cair de
        # "certo" para "acho" com a mesma pessoa não muda nada.
        if same and not (
            current["confidence"] == CONFIDENCE_MAYBE
            and level == CONFIDENCE_SURE
        ):
            return []

        self._set_current(person, score, level, now)

        # O vision_listener registra o evento no log (INFO).
        logger.debug(
            f"Reconhecimento: {person['name']} "
            f"(id {person_id}, {level}, cos {score:.2f})"
        )

        return [
            self._event(person, score, level, SOURCE_RECOGNITION, now)
        ]

    def _grow_provisional(
        self,
        person_id: int,
        vector,
        now: float
    ) -> None:

        """A provisória junta mais algumas amostras boas e diferentes."""

        gallery = self._load_gallery()
        mask = gallery["ids"] == person_id
        count = int(mask.sum())

        if count >= int(self.cfg["provisional_max_samples"]):
            return

        if count and float(
            (gallery["matrix"][mask] @ vector).max()
        ) >= float(self.cfg["enroll_dedup_similarity"]):
            return

        try:

            self.repo.add_embeddings(
                person_id,
                [vector],
                source="auto",
                now=now
            )

        except Exception as error:

            logger.debug(f"Pessoas: amostra não gravada: {error}")

    def _unknown_seen(
        self,
        vector,
        good: bool,
        now: float
    ) -> list:

        if self.current is not None:

            logger.info(
                f"Reconhecimento: rosto desconhecido no lugar de "
                f"{self.current['name']}"
            )

            self.current = None

        if not good or not self.cfg.get("provisional_enabled", True):
            return []

        self._unknown.append(vector)

        limit = int(self.cfg["provisional_max_samples"])

        if len(self._unknown) > limit:
            self._unknown = self._unknown[-limit:]

        needed = int(self.cfg["provisional_min_samples"])

        if len(self._unknown) < needed:
            return []

        samples = np.vstack(self._unknown)
        sims = samples @ samples.T
        pairs = sims[np.triu_indices(len(samples), k=1)]

        if (
            float(pairs.min()) < float(self.cfg["maybe_threshold"])
            or float(pairs.mean()) < float(self.cfg["threshold"])
        ):

            # Não é um rosto só (ou amostras ruins): descarta a mais velha.
            self._unknown.pop(0)

            return []

        return self._create_visitor(samples, now)

    def _create_visitor(
        self,
        samples,
        now: float
    ) -> list:

        self._unknown = []

        try:

            name = self.repo.next_visitor_name()
            person_id = self.repo.create(name, provisional=True, now=now)
            self.repo.add_embeddings(
                person_id,
                list(samples),
                source="auto",
                now=now
            )

            for old_id in self.repo.provisional_overflow(
                int(self.cfg["max_provisional"])
            ):

                if old_id != person_id:

                    logger.info(
                        f"Pessoas: provisória {old_id} apagada (limite de "
                        f"{self.cfg['max_provisional']})"
                    )

                    self.repo.delete(old_id)

        except Exception as error:

            logger.warning(f"Pessoas: visitante não criado: {error}")

            return []

        person = self.repo.get(person_id)

        self._set_current(person, 1.0, CONFIDENCE_SURE, now)
        self._streak_key = person_id
        self._last_seen_write[person_id] = now

        logger.info(
            f"Reconhecimento: rosto novo recorrente vira {name} "
            f"(id {person_id}, {len(samples)} amostras)"
        )

        return [self._event(person, 1.0, CONFIDENCE_SURE, SOURCE_VISITOR, now)]

    # ---------------------------------------------------------
    # Cadastro
    # ---------------------------------------------------------

    def start_enrollment(
        self,
        name: str,
        person_id: int | None = None,
        now: float | None = None,
        known: bool = False,
        exclude: int | None = None
    ) -> dict:

        """
        person_id: dica de quem é (o rosto decide no fim). known: a pessoa
        já era reconhecida. exclude: pessoa que o reconhecimento confundiu
        (correção); as amostras nunca vão para ela.
        """

        now = self.clock() if now is None else now

        with self._lock:

            self.enrollment = {
                "name": name,
                "person_id": person_id,
                "started": now,
                "samples": [],
                "quality": [],
                "last_at": None,
                "known": bool(known),
                "exclude": exclude,
            }

            # Sem aproveitar o último rosto visto: ele pode ser de outra
            # pessoa e viraria a âncora do cadastro (a 4 fps as amostras
            # chegam em poucos segundos).

            logger.info(
                f"Cadastro de rosto: {name} "
                f"(pessoa {person_id or 'nova'}), olhando a câmera"
            )

            return dict(self.enrollment, samples=len(self.enrollment["samples"]))

    def _feed_enrollment(
        self,
        vector,
        sharpness: float,
        good: bool,
        now: float
    ) -> list:

        enrollment = self.enrollment

        if not good:
            return []

        samples = enrollment["samples"]

        if samples:

            if (
                enrollment["last_at"] is not None
                and now - enrollment["last_at"] < 0.25
            ):
                return []

            sims = np.vstack(samples) @ vector

            # Mesma pose de antes: não acrescenta nada.
            if float(sims.max()) >= float(self.cfg["enroll_dedup_similarity"]):
                return []

            # Outro rosto entrou na frente: ignora.
            if float(sims.mean()) < float(self.cfg["maybe_threshold"]):
                return []

        samples.append(vector)
        enrollment["quality"].append(round(float(sharpness), 1))
        enrollment["last_at"] = now

        if len(samples) >= int(self.cfg["enroll_samples"]):
            return self._commit_enrollment(now)

        return []

    def _check_enrollment(
        self,
        now: float
    ) -> list:

        enrollment = self.enrollment

        if enrollment is None:
            return []

        if now - enrollment["started"] < float(
            self.cfg["enroll_timeout_seconds"]
        ):
            return []

        if len(enrollment["samples"]) >= int(self.cfg["enroll_min_samples"]):
            return self._commit_enrollment(now)

        logger.info(
            f"Cadastro de rosto de {enrollment['name']} sem amostras "
            f"suficientes ({len(enrollment['samples'])}); nada gravado"
        )

        self.last_enrollment = {
            "name": enrollment["name"],
            "person_id": enrollment["person_id"],
            "samples": len(enrollment["samples"]),
            "status": "incompleto",
            "at": now,
        }

        self.enrollment = None

        return [self._finished_event(enrollment)]

    def _face_match(
        self,
        samples,
        exclude: int | None = None
    ) -> dict[int, float]:

        """Similaridade média das amostras com cada pessoa (pelo rosto)."""

        scores: dict[int, list] = {}

        for vector in samples:
            for person_id, score in self._scores(vector).items():
                if person_id != exclude:
                    scores.setdefault(person_id, []).append(score)

        return {
            person_id: float(np.mean(values))
            for person_id, values in scores.items()
        }

    def _commit_enrollment(
        self,
        now: float
    ) -> list:

        """
        Decide pelo ROSTO, nunca pelo nome: as amostras vão para a pessoa
        cujo rosto bate (>= threshold); a dica person_id (provisória
        promovida, resposta ao "quem é você?") vale se bater ao menos o
        "acho"; senão nasce uma pessoa nova, mesmo com nome repetido.
        Nome diferente: só a provisória é renomeada; numa nomeada, só log.
        exclude (correção "não, eu sou X"): nunca a pessoa que errou.
        """

        enrollment = self.enrollment
        self.enrollment = None

        name = enrollment["name"]
        samples = enrollment["samples"]
        hint = enrollment["person_id"]
        exclude = enrollment.get("exclude")
        target = None

        try:

            scores = self._face_match(samples, exclude=exclude)
            best = max(scores, key=scores.get) if scores else None

            if best is not None and scores[best] >= float(self.cfg["threshold"]):
                target = best

            elif (
                hint is not None
                and hint != exclude
                and scores.get(hint, -1.0) >= float(self.cfg["maybe_threshold"])
            ):
                target = hint

            if target is None:

                target = self.repo.create(name, now=now)

                logger.info(
                    f"Cadastro de rosto: rosto novo, pessoa {target} ({name})"
                )

            else:

                person = self.repo.get(target)

                if person["name"] != name:

                    if person.get("provisional"):
                        self._name_locked(target, name, now)

                    else:

                        logger.info(
                            f"Cadastro de rosto: o rosto é de {person['name']} "
                            f"(id {target}), não de {name}; nome mantido"
                        )

            self.repo.add_embeddings(
                target,
                samples,
                quality=enrollment["quality"],
                source=SOURCE_ENROLLMENT,
                now=now,
                max_per_person=int(self.cfg["max_samples_per_person"])
            )

        except Exception as error:

            logger.warning(f"Cadastro de rosto de {name} falhou: {error}")

            self.last_enrollment = {
                "name": name,
                "person_id": target,
                "samples": len(samples),
                "status": "erro",
                "at": now,
            }

            return [self._finished_event(enrollment)]

        person = self.repo.get(target)

        self.last_enrollment = {
            "name": person["name"],
            "person_id": target,
            "samples": len(samples),
            "status": "ok",
            "at": now,
        }

        logger.info(
            f"Cadastro de rosto: {person['name']} (id {target}) com "
            f"{len(samples)} amostras"
        )

        self._set_current(person, 1.0, CONFIDENCE_SURE, now)
        self._streak_key = target
        self._unknown.clear()

        return [
            self._event(person, 1.0, CONFIDENCE_SURE, SOURCE_ENROLLMENT, now),
            self._finished_event(enrollment, person),
        ]

    def _finished_event(
        self,
        enrollment: dict,
        person: dict | None = None
    ) -> tuple:

        """Resultado do cadastro (o Cosmo fala; cognition/people/announcer)."""

        result = self.last_enrollment or {}

        return (
            FACE_ENROLLMENT_FINISHED,
            {
                "at": result.get("at"),
                "status": result.get("status"),
                "name": person["name"] if person else enrollment["name"],
                "person_id": int(person["id"]) if person else None,
                "samples": len(enrollment["samples"]),
                "known": bool(enrollment.get("known")),
            }
        )

    # ---------------------------------------------------------
    # Nome, correção e WebUI (event loop)
    # ---------------------------------------------------------

    def name_person(
        self,
        person_id: int,
        name: str,
        now: float | None = None,
        allow_named: bool = False
    ) -> int:

        """
        Dá nome à pessoa, que mantém o próprio id (o nome nunca junta
        pessoas). Por voz só a provisória é renomeada; allow_named=True
        (WebUI) renomeia qualquer uma. Devolve o id.
        """

        now = self.clock() if now is None else now

        with self._lock:

            person = self.repo.get(person_id)

            if person is None:
                raise ValueError(f"pessoa {person_id} não existe")

            if not person.get("provisional") and not allow_named:

                if person["name"] != name:

                    logger.info(
                        f"Pessoas: {person['name']} (id {person_id}) não é "
                        f"renomeada por voz para {name}"
                    )

                return int(person_id)

            return self._name_locked(person_id, name, now)

    def _name_locked(
        self,
        person_id: int,
        name: str,
        now: float
    ) -> int:

        self.repo.rename(person_id, name, now=now)

        person = self.repo.get(person_id)

        current = self.current

        if current is not None and current["person_id"] == int(person_id):

            changed = current["name"] != person["name"] or current["provisional"]

            current.update(
                name=person["name"],
                provisional=bool(person.get("provisional")),
            )

            if changed:

                self._outbox.append(
                    self._event(
                        person,
                        current["similarity"],
                        current["confidence"],
                        SOURCE_NAMED,
                        now
                    )
                )

        return int(person_id)

    def merge(
        self,
        source_id: int,
        target_id: int
    ) -> int:

        """
        Junta source em target (só por ação explícita na WebUI):
        embeddings e memórias passam para target; source some.
        """

        with self._lock:

            if int(source_id) == int(target_id):
                raise ValueError("escolha duas pessoas diferentes")

            if self.repo.get(source_id) is None or self.repo.get(target_id) is None:
                raise ValueError("pessoa não encontrada")

            self.repo.merge_into(int(source_id), int(target_id))

            target = self.repo.get(target_id)

            if self.current and self.current["person_id"] == int(source_id):

                self.current.update(
                    person_id=int(target_id),
                    name=target["name"],
                    provisional=bool(target.get("provisional")),
                )

            if self._streak_key == int(source_id):
                self._streak_key = int(target_id)

            logger.info(
                f"Pessoas: {source_id} juntada em {target['name']} "
                f"(id {target_id}) pela WebUI"
            )

            return int(target_id)

    def forget(
        self,
        person_id: int
    ) -> None:

        """Apaga a pessoa e os embeddings (WebUI)."""

        with self._lock:

            self.repo.delete(person_id)

            if self.current and self.current["person_id"] == int(person_id):
                self.current = None

            if self._streak_key == int(person_id):
                self._streak_key = None
                self._streak = 0

            self._last_seen_write.pop(int(person_id), None)

    def rename(
        self,
        person_id: int,
        name: str
    ) -> int:

        """Renomear pela WebUI (qualquer pessoa; nunca junta)."""

        return self.name_person(person_id, name, allow_named=True)

    def drain_events(self) -> list:

        with self._lock:

            events, self._outbox = self._outbox, []

            return events

    def reset(
        self,
        reason: str = ""
    ) -> None:

        """Presença acabou (saiu/escureceu): ninguém na frente."""

        with self._lock:

            if self.current is not None:

                logger.debug(
                    f"Reconhecimento: {self.current['name']} fora de vista "
                    f"({reason})"
                )

            self.current = None
            self._streak_key = None
            self._streak = 0
            self._unknown.clear()

    # ---------------------------------------------------------
    # Leitura
    # ---------------------------------------------------------

    def current_person(self) -> dict | None:

        # Sem o lock: o prompt não espera o SFace da thread da câmera.
        current = self.current

        return dict(current) if current else None

    def confirmed_person(
        self,
        now: float | None = None,
        within: float = 30.0
    ) -> dict | None:

        """
        Pessoa CONFIRMADA (F4 R2): reconhecida com certeza ("certo") e com
        o rosto visto nos últimos `within` s. É a única que lê e grava
        memória, curiosidade e intimidade; "acho que é" ou rosto sumido
        ficam só com as globais.
        """

        now = self.clock() if now is None else now
        current = self.current

        if (
            not current
            or current.get("confidence") != CONFIDENCE_SURE
            or now - float(current.get("last_at") or 0.0) > within
        ):
            return None

        return dict(current)

    def confirmed_person_id(
        self,
        now: float | None = None
    ) -> int | None:

        person = self.confirmed_person(now)

        return person["person_id"] if person else None

    def current_person_id(self) -> int | None:

        current = self.current

        return current["person_id"] if current else None

    def face_visible(
        self,
        now: float | None = None,
        within: float = 5.0
    ) -> bool:

        now = self.clock() if now is None else now
        face = self.last_face

        return face is not None and now - face["at"] <= within

    def snapshot(self) -> dict:

        with self._lock:

            enrollment = None

            if self.enrollment:

                enrollment = {
                    "name": self.enrollment["name"],
                    "person_id": self.enrollment["person_id"],
                    "samples": len(self.enrollment["samples"]),
                    "started": self.enrollment["started"],
                }

            return {
                "enabled": self.enabled,
                "current": dict(self.current) if self.current else None,
                "enrollment": enrollment,
                "last_enrollment": self.last_enrollment,
                "last_result": self.last_result,
                "recognitions": self.recognitions,
                "avg_ms": round(self.avg_ms, 1),
            }


face_identity = FaceIdentity()
