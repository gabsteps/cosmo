"""
Apresentações por voz (F4.1): quem é quem.

- "Cosmo, esse sou eu, Gabriel" / "meu nome é X" / "me chamo X": dá o
  nome a quem está na frente (promove a provisória, mantendo o histórico)
  e abre o cadastro (5 a 10 amostras do rosto, olhando e virando a
  cabeça um pouco).
- "Não, eu sou X": corrige quem está na frente (decidido pelo rosto):
  provisória ganha o nome; nomeada nunca é renomeada por voz nem recebe
  as amostras, que vão para quem o rosto indicar ou para uma pessoa nova.
- O nome nunca identifica ninguém: dois "Gabriel" são duas pessoas.
- Resposta ao "quem é você?" do Cosmo (comportamento quem_e_voce): por
  answer_ttl_seconds, "sou o X", "é o X", "meu nome é X" ou só "X" dão o
  nome ao visitante perguntado.

Tudo local: nada vai para o LLM nem para a nuvem. Com o reconhecimento
desligado (sem modelos ou sem visão), as frases seguem para a conversa
normal.
"""

import random
import re
import sys
import time
import unicodedata

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)


KIND_INTRO = "intro"
KIND_CORRECTION = "correction"
KIND_ANSWER = "answer"

DEFAULTS = {
    "ask_name_enabled": True,
    # "Recorrente": visto em pelo menos tantas aparições diferentes.
    "ask_min_sightings": 2,
    "ask_cooldown_hours": 6.0,
    "ask_max": 3,
    "answer_ttl_seconds": 60.0,
}

# Palavras que nunca são nome (já sem acento): pronomes, artigos,
# conectivos, verbos e interjeições comuns, adjetivos de humor/jeito.
NOT_NAMES = frozenset("""
    nao sim sei seu sua voce eu ele ela nos eles elas ninguem alguem nada
    quem que qual como onde quando um uma uns umas muito muita pouco
    bem mal aqui ai la ali cosmo cosmos cosme amigo amiga robo menino
    menina garoto garota crianca homem mulher dono dona pai mae filho filha
    irmao irma esse essa este esta isso isto aquilo mesmo mesma teu tua
    o a os as de do da dos das e ou mas porque por pra pro para com sem se
    legal grande pequeno pequena feliz triste cansado cansada bom boa ok oi
    ola tchau obrigado obrigada segredo importa falo conto digo vou vai
    vamos posso pode podia quero queria acho tambem so ja agora hoje
    humano humana gente pessoa visitante meu minha nome adivinha advinha
    descobre chuta esqueci lembro sabe sabia ser sou era foi estou esta
    to ta tava tou tenho tem ter fico fica ficar falar dizer contar brincar
    jogar ver olhar ouvir dificil facil bonito bonita feio feia estranho
    estranha complicado complicada comprido curto engracado engracada
    chato chata bobo boba capaz lindo linda esperto esperta inteligente
    forte fraco rapido devagar novo nova velho velha alto alta baixo baixa
    melhor pior certo errado assim talvez claro beleza show tranquilo
    nossa eita oxe uai ue hum hm ha ahn eh ah oh atencao igual normal
    sozinho sozinha ninguem tudo todo toda coisa coisas
""".split())

# Conectivos aceitos no meio de um nome ("Ana de Souza").
NAME_LINKS = frozenset({"de", "da", "do", "dos", "das"})

# Antes de "eu sou", estas palavras tiram o sentido de correção
# ("não sei se eu sou capaz", "não acho que eu sou").
NOT_CLAUSE_START = frozenset({
    "se", "que", "quando", "porque", "onde", "como", "nao", "sei",
})

LEADING = frozenset({
    "cosmo", "cosmos", "cosme", "oi", "ei", "olha", "ah", "ahn", "entao",
    "bom", "bem", "e", "ola", "opa", "hum", "uai", "ue",
})

TRAILING = frozenset({
    "cosmo", "cosmos", "cosme", "ta", "viu", "ok", "prazer", "beleza",
    "tudo", "bem", "certo", "sabe", "ne", "hein", "tchau",
})

_NAME = r"(?P<name>[a-z]+(?: [a-z]+){0,3})"

INTRO_PATTERNS = (
    re.compile(
        r"^(?:esse|este|essa|esta|aqui|isso)(?: aqui)? (?:sou|e) eu"
        r"(?: mesmo| mesma)?(?: o| a)? " + _NAME + r"$"
    ),
    re.compile(r"^(?:o |e )?meu nome (?:e|eh) (?:o |a )?" + _NAME + r"$"),
    re.compile(r"^(?:eu )?me chamo " + _NAME + r"$"),
)

# Correção: "eu sou" começando a oração depois de não/errou (ver
# _correction_name); nunca "se sou"/"não sou".
CORRECTION_START = re.compile(r"^(?:nao|errou|errado|errada|eu nao sou)\b")
CORRECTION_TAIL = re.compile(r"\beu sou(?: o| a)? " + _NAME + r"$")

ANSWER_PATTERNS = (
    re.compile(r"^(?:eu )?sou(?: o| a) " + _NAME + r"$"),
    re.compile(r"^(?:o |e )?meu nome (?:e|eh) (?:o |a )?" + _NAME + r"$"),
    re.compile(r"^(?:eu )?me chamo " + _NAME + r"$"),
    re.compile(r"^(?:e|eh)(?: o| a) " + _NAME + r"$"),
    # Só o nome: uma palavra ("Gabriel", "é a Maria" -> "a maria").
    re.compile(r"^(?:o |a )?(?P<name>[a-z]+)$"),
)

INTRO_REPLIES = (
    "Prazer, {name}! Olha pra mim e vira a cabeça devagarinho pros lados, que eu quero decorar seu rosto.",
    "Oba, {name}! Deixa eu te olhar direitinho... vira um pouquinho pra um lado e pro outro.",
)

FAR_REPLIES = (
    "Prazer, {name}! Chega mais pertinho e olha pra mim, pra eu decorar seu rosto.",
)

ANSWER_REPLIES = (
    "{name}! Prazer, {name}! Agora eu não esqueço mais. Olha pra mim um pouquinho?",
    "Ahh, {name}! Que nome legal. Deixa eu te olhar direitinho pra lembrar.",
)

CORRECTION_REPLIES = (
    "Opa, desculpa, {name}! Olha pra mim um pouquinho pra eu não errar de novo.",
    "Ih, confundi! Foi mal, {name}. Deixa eu te olhar melhor.",
)

KNOWN_REPLIES = (
    "Eu sei, {name}! Eu lembro de você.",
    "Claro que eu sei, {name}!",
)


def _strip_accents(word: str) -> str:

    return "".join(
        char
        for char in unicodedata.normalize("NFD", word)
        if unicodedata.category(char) != "Mn"
    )


def _words(text: str) -> tuple[list[str], list[str]]:

    """(palavras sem acento, as mesmas com acento), alinhadas."""

    original = re.findall(r"[^\W\d_]+", (text or "").lower())
    plain = [_strip_accents(word) for word in original]

    pairs = [
        (p, o)
        for p, o in zip(plain, original)
        if re.fullmatch(r"[a-z]+", p)
    ]

    return [p for p, _ in pairs], [o for _, o in pairs]


def normalize(text: str) -> str:

    return " ".join(_words(text)[0])


def _trim(words: list[str]) -> tuple[int, int]:

    """Índices [início, fim) sem vocativos/cortesias nas pontas."""

    start, end = 0, len(words)

    while start < end and words[start] in LEADING:
        start += 1

    while end > start and words[end - 1] in TRAILING:
        end -= 1

    return start, end


def clean_name(
    plain: list[str],
    original: list[str] | None = None
) -> str | None:

    """
    Nome falado -> "Gabriel" / "Ana de Souza" / "João" (com o acento da
    fala); None se não parece nome.
    """

    original = original or plain
    start, end = _trim(plain)
    words = plain[start:end]
    shown = original[start:end]

    if not words or len(words) > 3:
        return None

    for index, word in enumerate(words):

        if index and word in NAME_LINKS and index < len(words) - 1:

            # "difícil de falar": de + infinitivo não é sobrenome.
            if re.search(r"(?:ar|er|ir)$", words[index + 1]):
                return None

            continue

        if len(word) < 2 or word in NOT_NAMES:
            return None

    return " ".join(
        shown[index] if words[index] in NAME_LINKS
        else shown[index].capitalize()
        for index in range(len(words))
    )


def _correction(plain: str) -> tuple[int, int] | None:

    """
    (índice da 1ª palavra do nome, nº de palavras) para "não, eu sou X" /
    "eu não sou Y, eu sou X"; None se "eu sou" não começa uma oração.
    """

    if not CORRECTION_START.match(plain):
        return None

    found = CORRECTION_TAIL.search(plain)

    if not found:
        return None

    before = plain[: found.start()].split()

    # "não, eu sou X": "não" é a primeira palavra. Senão, a palavra antes
    # de "eu sou" não pode ligar orações ("não sei se eu sou capaz").
    lead = {"nao", "errou", "errado", "errada", "cosmo"}

    if before and not all(word in lead for word in before):

        if before[-1] in NOT_CLAUSE_START:
            return None

    first = plain[: found.start("name")].count(" ")
    count = found.group("name").count(" ") + 1

    return first, count


def parse(
    text: str,
    expecting_answer: bool = False
) -> tuple[str, str] | None:

    """(tipo, nome) ou None. Respostas soltas só valem com pergunta pendente."""

    plain_words, original_words = _words(text)
    start, end = _trim(plain_words)
    plain_words = plain_words[start:end]
    original_words = original_words[start:end]
    plain = " ".join(plain_words)

    if not plain:
        return None

    correction = _correction(plain)

    if correction is not None:

        first, count = correction

        name = clean_name(
            plain_words[first:first + count],
            original_words[first:first + count]
        )

        if name:
            return KIND_CORRECTION, name

    groups = [
        (KIND_INTRO, INTRO_PATTERNS),
    ]

    if expecting_answer:
        groups.append((KIND_ANSWER, ANSWER_PATTERNS))

    for kind, patterns in groups:

        for pattern in patterns:

            found = pattern.match(plain)

            if not found:
                continue

            first = plain[: found.start("name")].count(" ")
            count = found.group("name").count(" ") + 1

            name = clean_name(
                plain_words[first:first + count],
                original_words[first:first + count]
            )

            if name:
                return kind, name

    return None


# Frases de uma fala (o Whisper pontua): . ! ? ; e vírgula seguida de "e".
_SENTENCE_SPLIT = re.compile(r"[.!?;…]+|,\s*(?=e\b)", re.IGNORECASE)


def sentences(text: str) -> list[str]:

    return [
        part.strip()
        for part in _SENTENCE_SPLIT.split(text or "")
        if part and part.strip()
    ]


def parse_utterance(
    text: str,
    expecting_answer: bool = False
) -> tuple[str, str, bool] | None:

    """
    (tipo, nome, só_apresentação) procurando a apresentação em cada frase
    da fala. só_apresentação=False: há mais conteúdo (vai para o LLM).
    As proteções do parse() valem por frase.
    """

    parts = sentences(text)

    for index, part in enumerate(parts):

        parsed = parse(part, expecting_answer=expecting_answer)

        if parsed is None:
            continue

        rest = [
            other
            for position, other in enumerate(parts)
            if position != index
        ]

        def has_content(other: str) -> bool:

            start, end = _trim(_words(other)[0])

            return end > start

        # Outras frases só com vocativo/cortesia ("Oi, Cosmo.") não contam.
        only = not any(has_content(other) for other in rest)

        return parsed[0], parsed[1], only

    return None


def _settings(cfg: dict | None) -> dict:

    settings = dict(DEFAULTS)

    settings.update(
        cfg
        if cfg is not None
        else (config.get("faces", default={}) or {})
    )

    return settings


class Introductions:

    def __init__(
        self,
        identity=None,
        repo=None,
        cfg: dict | None = None,
        clock=time.time,
        rng: random.Random | None = None,
        vision_running=None
    ):

        self.cfg = _settings(cfg)
        # Câmera contínua rodando? Sem ela, "meu nome é" vai para o LLM.
        self._vision_running = vision_running or _vision_running
        self._identity = identity
        self._repo = repo
        self.clock = clock
        self.rng = rng or random.Random()

        # Pergunta "quem é você?" esperando resposta.
        self.pending: dict | None = None

    @property
    def identity(self):

        if self._identity is None:

            from cosmo.vision.recognition.identity import face_identity

            self._identity = face_identity

        return self._identity

    @property
    def repo(self):

        if self._repo is None:

            from cosmo.data.database.repositories.person_repository import (
                person_repository
            )

            self._repo = person_repository

        return self._repo

    # ---------------------------------------------------------
    # "Quem é você?" (BehaviorEngine)
    # ---------------------------------------------------------

    def ask_candidate(
        self,
        now: float | None = None
    ) -> dict | None:

        """Visitante recorrente na frente que pode ser perguntado agora."""

        if not self.cfg.get("ask_name_enabled", True):
            return None

        now = self.clock() if now is None else now

        current = self.identity.current_person()

        if (
            not current
            or not current.get("provisional")
            or current.get("confidence") != "certo"
        ):
            return None

        person = self.repo.get(current["person_id"])

        if not person or not person.get("provisional"):
            return None

        if int(person.get("sightings") or 0) < int(self.cfg["ask_min_sightings"]):
            return None

        if int(person.get("ask_count") or 0) >= int(self.cfg["ask_max"]):
            return None

        asked_at = person.get("asked_at")

        if asked_at is not None and now - float(asked_at) < float(
            self.cfg["ask_cooldown_hours"]
        ) * 3600.0:
            return None

        return person

    def mark_asked(
        self,
        person_id: int,
        now: float | None = None
    ) -> None:

        now = self.clock() if now is None else now

        self.repo.mark_asked(person_id, now)

        self.pending = {
            "person_id": int(person_id),
            "at": now,
        }

        logger.info(
            f"Pessoas: perguntou o nome do visitante {person_id}"
        )

    # ---------------------------------------------------------
    # Cumprimento pelo nome (F4 R2, BehaviorEngine)
    # ---------------------------------------------------------

    def greet_candidate(
        self,
        now: float | None = None,
        anyone: bool = False
    ) -> dict | None:

        """
        Pessoa reconhecida com certeza que pode ser cumprimentada pelo
        nome agora: {id, name, key}, key = faixa de intimidade ou
        "visitante". anyone=True: qualquer pessoa reconhecida (sem olhar
        o cooldown), para o cumprimento genérico saber que não é com ele.
        """

        now = self.clock() if now is None else now
        current = self.identity.current_person()

        if not current:
            return None

        if anyone:
            return {"id": current["person_id"], "name": current["name"]}

        # Só a pessoa confirmada ("certo" + rosto visto há pouco).
        confirmed = getattr(self.identity, "confirmed_person", None)

        if confirmed is not None:

            if not confirmed():
                return None

        elif current.get("confidence") != "certo":
            return None

        person = self.repo.get(current["person_id"])

        if not person:
            return None

        last = person.get("last_greeted")
        cooldown = float(
            config.get("people", "greet_cooldown_hours", default=3) or 3
        ) * 3600.0

        if last is not None and now - float(last) < cooldown:
            return None

        if person.get("provisional"):
            key = "visitante"

        else:

            from cosmo.cognition.people.intimacy import intimacy

            # Pela linha já lida (mesmo banco deste repositório).
            key = intimacy.band(intimacy._decayed(person, now))

        return {
            "id": int(person["id"]),
            "name": person["name"],
            "key": key,
        }

    def mark_greeted(
        self,
        person_id: int,
        now: float | None = None
    ) -> None:

        self.repo.mark_greeted(
            person_id,
            self.clock() if now is None else now
        )

    def expecting_answer(
        self,
        now: float | None = None
    ) -> bool:

        now = self.clock() if now is None else now

        if self.pending is None:
            return False

        if now - self.pending["at"] > float(self.cfg["answer_ttl_seconds"]):
            self.pending = None
            return False

        return True

    # ---------------------------------------------------------
    # Fala
    # ---------------------------------------------------------

    def handle_text(
        self,
        text: str,
        now: float | None = None
    ) -> str | None:

        """Resposta local para apresentação/correção, ou None."""

        now = self.clock() if now is None else now

        try:

            # A frase primeiro (barato); a visão só se for apresentação.
            parsed = parse_utterance(
                text,
                expecting_answer=self.expecting_answer(now)
            )

            if (
                parsed is None
                or not self.identity.enabled
                or not self._vision_running()
            ):
                return None

            kind, name, only = parsed

            reply = self._act(kind, name, now)

            if only:
                return reply

            # Apresentação no meio de outra conversa ("Meu nome é
            # Gabriel. E você?"): o cadastro segue em background e a fala
            # vai inteira para o LLM; o "Pronto, agora te conheço" sai
            # depois, pelo announcer.
            logger.info(
                f"Pessoas: apresentação de {name} no meio da fala; "
                f"cadastro em background, conversa segue"
            )

            return None

        except Exception as error:

            logger.warning(
                f"Pessoas: apresentação não tratada ({error}); segue a conversa"
            )

            return None

    def _act(
        self,
        kind: str,
        name: str,
        now: float
    ) -> str:

        identity = self.identity
        current = identity.current_person()

        if kind == KIND_ANSWER:

            person_id = self.pending["person_id"]
            self.pending = None

            # Só vale se quem está na frente (pelo rosto) ainda é o
            # visitante perguntado e continua provisório.
            if not (
                current
                and current["person_id"] == person_id
                and current.get("provisional")
            ):

                logger.info(
                    f"Pessoas: resposta ao 'quem é você?' descartada "
                    f"(na frente: {current and current['person_id']}, "
                    f"perguntado: {person_id})"
                )

                return None

            final_id = self._name(person_id, name, now)

            identity.start_enrollment(name, person_id=final_id, now=now)

            logger.info(
                f"Pessoas: visitante {person_id} disse que é {name} "
                f"(pessoa {final_id})"
            )

            return self._reply(ANSWER_REPLIES, name)

        # Apresentação ou correção mudam quem está na frente.
        self.pending = None

        if current and current["name"].lower() == name.lower() and not (
            current.get("provisional")
        ):

            # Já sabia: aproveita para juntar mais amostras.
            identity.start_enrollment(
                name,
                person_id=current["person_id"],
                now=now,
                known=True
            )

            return self._reply(KNOWN_REPLIES, name)

        if current and current.get("provisional"):

            final_id = self._name(current["person_id"], name, now)

            identity.start_enrollment(name, person_id=final_id, now=now)

            logger.info(
                f"Pessoas: {current['name']} agora é {name} "
                f"(pessoa {final_id})"
            )

            return self._reply(
                CORRECTION_REPLIES if kind == KIND_CORRECTION
                else INTRO_REPLIES,
                name
            )

        exclude = None

        if current and kind == KIND_CORRECTION:

            # "Não, eu sou X" com uma nomeada na frente: o reconhecimento
            # errou. Ela não muda e não recebe as amostras; quem decide o
            # destino é o rosto (outra pessoa existente ou uma nova).
            exclude = current["person_id"]

            logger.info(
                f"Pessoas: não é {current['name']} (id {exclude}); "
                f"diz que é {name}"
            )

            identity.reset("correção")

        visible = identity.face_visible(now)

        # Sem dica: o rosto decide no fim do cadastro (nunca o nome).
        identity.start_enrollment(
            name,
            person_id=None,
            now=now,
            exclude=exclude
        )

        if kind == KIND_CORRECTION:
            return self._reply(CORRECTION_REPLIES, name)

        return self._reply(INTRO_REPLIES if visible else FAR_REPLIES, name)

    def _name(
        self,
        person_id: int,
        name: str,
        now: float
    ) -> int:

        try:
            return self.identity.name_person(person_id, name, now=now)

        except ValueError as error:

            logger.info(f"Pessoas: nome não aplicado ({error})")

            return person_id

    def _reply(
        self,
        options: tuple,
        name: str
    ) -> str:

        return self.rng.choice(options).format(name=name)


def _vision_running() -> bool:

    module = sys.modules.get("cosmo.vision.vision_stream")
    stream = getattr(module, "vision_stream", None) if module else None

    return bool(stream is not None and getattr(stream, "running", False))


introductions = Introductions()


def current_person_id() -> int | None:

    """Quem está na frente agora (para a memória por pessoa, F3.6/R2)."""

    try:

        from cosmo.vision.recognition.identity import face_identity

        return face_identity.current_person_id()

    except Exception:
        return None
