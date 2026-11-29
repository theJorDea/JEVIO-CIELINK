"""Deterministic training consultation with a local address directory."""
import json
import re
from datetime import date
from decimal import Decimal

from .addresses import DemoAddressAdapter, DemoCoverageAdapter, normalize_spoken_house
from .domain import Address, NoOffer, QuoteRequest, SessionState
from . import gemini
from .equipment_intent import classify_equipment
from .quotes import DUAL_CALLS, GAMING, REMOTE_WORK, FIXTURES, FixtureQuoteAdapter
from .speculation import Mode, SpeculationCoordinator


_GREETING = re.compile(r'^(алло|алё|здравствуйте|привет|добрый (?:день|вечер)|доброе утро)\b[,.!?\s]*', re.IGNORECASE)
_CONNECTION_REQUEST = re.compile(
    r'^(?:(?:я\s+)?(?:хочу|хотел[а]? бы)|мне нужно|мне надо|можно|можете(?:\s+ли)?|можно\s+ли)\s+'
    r'(?:у вас\s+)?(?:подключить|провести|оформить)\s+(?:себе\s+)?(?:домашний\s+)?интернет\b'
)
_BUDGET = re.compile(
    r'(?:(сегодня|сейчас|при подключении|ежемесячно)\s+)?'
    r'(?:(?:мой\s+)?бюджет\s+|(?:я\s+)?(?:хочу|могу|готов(?:а)?)\s+(?:платить|внести|потратить)\s+)?'
    r'(?:до|не больше|не дороже|максимум)\s+(\d+)\s*(?:₽|рублей|рубля|руб\.?)?'
    r'\s*(после скидки|после акции|в месяц|сегодня|при подключении)?'
)
_NEGOTIATED_BUDGET = re.compile(
    r'\b(?:за|по цене)\s+(\d+)\s*(?:₽|руб\w*|руб\.?)\b', re.IGNORECASE
)
_PRICE_QUESTION = re.compile(
    r'\bсколько\s+(?:(?:я|мы)\s+)?(?:буду|будем|будет)?\s*'
    r'(?:стоить|стоит|нужно|надо|платить|внести|обойдётся|обойдется)\b'
    r'|\bсколько\s+(?:будет|это)\s+(?=(?:стоить|в\s+месяц|руб\w*|'
    r'тариф\w*|цен\w*|подключ\w*|после\s+(?:акци\w*|скидк\w*)))'
    r'|\bсколько\s+(?:всего|итого|вс[её])(?:\s+(?:при подключении|с роутером|в месяц))?$'
    r'|^(?:а\s+)?(?:какая цена|по цене|можно подешевле|есть что-нибудь дешевле)\b'
)
_CONNECTION_INTENT = re.compile(r'\b(?:подключить|подключиться|провести)\b')
_ADDRESS_WORDS = re.compile(r'\b(?:улица|улице|дом|корпус|дробь|строение|литера)\b')
_HOUSE_UNKNOWN = re.compile(
    r'(?:номер дома[ ,]+(?:я )?не (?:знаю|помню)|(?:я )?не (?:знаю|помню)[ ,]+номер дома)'
)
_MOVE_BUILDING = re.compile(
    r'\b(?:(?:секунду|ой)[\s,.…!]+)?(?:это я сейчас тут живу[\s,.…!]+)?'
    r'переезжа(?:ю|ем) во? (?P<prefix>корпус )?(?P<value>первый|второй|третий|один|два|три|\d+)'
    r'(?:[-‑–](?:й|ый|ой))?(?P<suffix> корпус)?$'
)
_ADDRESS_TRAILING_CLAUSE = re.compile(
    r'[\s,.!;]+(?:улица (?:та же|прежняя)|(?:мне |нам )?нужен (?:домашний )?интернет'
    r'(?: в (?:новую )?квартиру| домой)?|хочу (?:подключить|провести) интернет в квартиру)$'
)
_CORRECT_BUILDING = re.compile(
    r'^(?:(?:а|ой|нет|секунду|подождите|точнее|поправка)[\s,.…!]+)*'
    r'(?:(?:(?:я|мы) )?переезжа(?:ю|ем)[\s,.…!]+)?'
    r'(?:правильный|новый|нужный) (дом|корпус) (.+)$'
)
_ADDRESS_CORRECTION = re.compile(
    r'\s*[.,]?\s*(?:нет\s*[,.]?\s*)?(?:точнее|вернее|поправка)\b[ ,.]*'
    r'(?P<component>(?:корпус|строение|литера|дробь)\s+\w+)$'
)
_SPEED_QUESTION = re.compile(
    r'(?:(?:а |ну |подскажите |пожалуйста |я )*)'
    r'(?:(?:хотел[а]? бы|хочу) (?:узнать|уточнить) |меня интересует )?'
    r'(?:как(?:ая|ую) (?:у меня |будет |там )?)?скорост[ьи]'
    r'(?: (?:подключения|интернета|по (?:моему|этому) адресу|у (?:этого|вашего) тарифа|будет))*'
)
_HOUSEHOLD = (
    (GAMING, re.compile(r'(?<!не )\b(?:чтобы (?:вот )?(?:можно было )?играть|для (?:онлайн[- ]?)?игр)\b')),
    (DUAL_CALLS, re.compile(
        r'\b(?:(?:у (?:нас|меня)(?: с (?:мужем|женой))?|у обоих)\s+)?'
        r'(?:(?:два\s+)?(?:созвон\w*|видеозвон\w*|звонк\w*)\s+(?:идут\s+)?одновременно'
        r'|(?:два\s+одновременных|одновременн\w+|одновременно\s+оба)\s+(?:созвон\w*|видеозвон\w*|звонка))\b')),
    (REMOTE_WORK, re.compile(r'\b(?:работаем\s+(?:из дома|на удал[её]нке)\s+вдво[её]м|'
                             r'(?:вдво[её]м\s+работаем|работаем\s+вдво[её]м)\s+(?:из дома|на удал[её]нке)|'
                             r'(?:мы\s+)?(?:оба|с (?:мужем|женой))\s+работаем\s+(?:из дома|на удал[её]нке))\b')),
)
_COMPARE_TARIFFS = re.compile(
    r'\b(?:сравни(?:те|ть)?|сравним|чем (?:они |тарифы |варианты )?отличаются|'
    r'какие (?:ещ[её] )?(?:есть )?(?:тарифы|варианты)|(?:другой|другие) тариф\w*|'
    r'разница между (?:тарифами|вариантами))\b'
)
_TARIFF_FEATURE = r'первый|второй|без акции|без скидки|обычный|со скидкой|с акцией|по акции|акционный'
_TARIFF_CHOICE = re.compile(
    r'(?:(?:а|ну|да|нет|я|мы|тогда|лучше|давайте|пожалуйста) )*'
    r'(?:(?:бер[её]м|беру|возьм[её]м|возьму|выбираю|выбираем|хочу|оставьте|'
    r'(?:поменяйте|поменяем|замените|перейд[её]м) на) )?'
    rf'(?P<description>(?:{_TARIFF_FEATURE}|тариф|вариант|который|тот|не|а|но|и|или)'
    rf'(?: (?:{_TARIFF_FEATURE}|тариф|вариант|который|тот|не|а|но|и|или))*)'
)
_AFTER_PROMO = re.compile(r'\b(?:после (?:акции|скидки)|потом|(?:акци\w*|скидк\w*) (?:законч\w*|заканч\w*))\b')
_EQUIPMENT = json.loads((FIXTURES / 'equipment.json').read_text(encoding='utf-8'))
_ROUTER = re.compile(r'\bроутер\w*\b')
_ROUTER_FOLLOWUP = re.compile(
    r'\b(?:он|его|него|вариант\w*|модел\w*|разниц\w*|отлича\w*|гаранти\w*|доставк\w*|рассрочк\w*)\b'
)
_EQUIPMENT_OPTION = re.compile(r'\b(перв\w*|втор\w*|[12]|базов\w*|двухдиапазон\w*)\b')
_EQUIPMENT_ACTION = re.compile(
    r'\b(?:давайте|выберу|беру|возьму|возьм[её]м|подойд[её]т|оставьте|запишите|хочу|нужен|мне бы|остановимся)\b'
)
_EQUIPMENT_QUESTION = re.compile(r'\b(?:сколько|стоит|поч[её]м|цена|цену|разниц\w*|чем|лучше)\b')


def normalize_address_utterance(text: str, *, known_corpus=None):
    phrase = normalize_spoken_house(text.strip(' .!?').casefold())
    phrase = _ADDRESS_TRAILING_CLAUSE.sub('', phrase)
    phrase = re.sub(r'\b(дом|корпус|строение)\s+(\d+)[-‑–](?:й|ый|ой|е|ое)\b', r'\1 \2', phrase)
    if correction := _CORRECT_BUILDING.fullmatch(phrase):
        phrase = f'{correction[1]} {correction[2]}'
    move = _MOVE_BUILDING.search(phrase)
    if move:
        previous = phrase[:move.start()].rstrip(' ,.!?…')
        old_corpus = re.search(r'\bкорпус\s+(?:\d+|[а-яё]+)$', previous)
        if old_corpus:
            phrase = previous[:old_corpus.start()] + f'корпус {move["value"]}'
        elif not previous and (move['prefix'] or move['suffix'] or known_corpus):
            phrase = f'корпус {move["value"]}'
    phrase = re.sub(r'^(?:(?:а|ой|нет|(?:я )?ошиб(?:ся|лась)|вс[её][- ]таки|точнее|вернее|поправка)[ ,.]+)+'
                    r'(?=(?:дом|корпус|строение|литера|дробь)\b)', '', phrase)
    phrase = re.sub(r'^(?:да|так|ну|здравствуйте|алло)[,.!\s]+', '', phrase)
    phrase = re.sub(
        r'^(?:(?:ладно|хорошо|так|смотри(?:те)?|вот|значит|короче)[,.!\s]+)+',
        '', phrase,
    )
    phrase, connection_intro = _CONNECTION_REQUEST.subn('', phrase)
    if connection_intro:
        phrase = re.sub(r'^[\s,.]*(?:в (?:новую )?(?:квартиру|дом)|(?:к себе )?домой)\b', '', phrase)
    phrase = phrase.lstrip(' ,.')
    phrase = re.sub(r'^номер дома\b', 'дом', phrase)
    phrase = re.sub(
        r'^(?:(?:ладно|хорошо|так)[,\s]+)*(?:(?:по адресу|мой адрес|адрес (?:такой|подключения))\b|'
        r'(?:я\s+)?(?:сейчас\s+)?(?:живу|нахожусь)\b)\s*(?:на\s+)?[ ,.:—-]*',
        '', phrase,
    )
    # Preserve a spoken component correction before splitting comma-separated clauses.
    phrase = re.sub(r'\bой[ ,.]+нет[ ,.]+(?=(?:корпус|строение|литера|дробь)\b)', 'точнее ', phrase)
    return phrase


def split_household_needs(text, split_street):
    retained = []
    needs = []
    for clause in re.split(r'[,:;!?]|\.\s+', text):
        matches = [need for need, pattern in _HOUSEHOLD if pattern.search(clause.casefold())]
        if matches:
            for need in matches:
                if need not in needs:
                    needs.append(need)
            for _, pattern in _HOUSEHOLD:
                clause = pattern.sub('', clause.casefold()).strip(' ,.')
            street, _ = split_street(clause)
            if not (street or _ADDRESS_WORDS.search(clause) or _BUDGET.search(clause) or re.match(r'^\d', clause)):
                continue
        retained.append(clause)
    return (', '.join(retained) if needs else text), needs


class Consultation:
    def __init__(self, quotes: FixtureQuoteAdapter, mode: Mode = 'sequential'):
        self.addresses = DemoAddressAdapter(quotes.demo_store)
        self.coverage = DemoCoverageAdapter(quotes.demo_store)
        self.quotes = quotes
        self.base = ''
        self.coverage_status = None
        self.reads = SpeculationCoordinator(self.coverage, quotes, mode=mode)
        self.prepared = None
        self.proposed_action = None
        self.awaiting_budget = None
        self.pending_street = None
        self.pending_component = ''
        self.pending_house = None
        self.unresolved_address = None
        self.connection_requested = False
        self.lookup_trace = {}
        self.unrecognized_turns = 0
        self.needs_rephrase = False
        self.discussing_equipment = False
        self.selected_equipment = None
        self.presented_equipment = ()
        self.presented_tariffs = ()
        self.priced_comparison = None
        self.comparison_requested = False

    @staticmethod
    def _parse(state: SessionState, text: str):
        phrase = normalize_address_utterance(text, known_corpus=state.address and state.address.corpus)
        # Keep domain values separate from speech revisions; never erase budget on an address correction.
        parts = re.split(r'[,;]|\s+и\s+|\s+(?=(?:мой\s+)?бюджет\b)', phrase)
        address_parts = []
        has_budget = False
        missing_budget = None
        for part in parts:
            part = part.strip()
            part = re.sub(r'\b(до|не больше|максимум) двух тысяч\b', r'\1 2000', part)
            budget = _BUDGET.fullmatch(part)
            if budget:
                field = ('budget_today' if budget[1] in ('сегодня', 'сейчас', 'при подключении')
                         or budget[3] in ('сегодня', 'при подключении') else 'monthly_budget')
                value = Decimal(budget[2])
                if getattr(state, field) != value:
                    setattr(state, field, value)
                    state.revisions[field] = state.revisions.get(field, 0) + 1
                has_budget = True
            elif (negotiated := _NEGOTIATED_BUDGET.search(part)) and re.search(
                    r'\b(?:дорого|договор(?:иться|имся)?|дешевле|можем)\b', part):
                value = Decimal(negotiated[1])
                if state.monthly_budget != value:
                    state.monthly_budget = value
                    state.revisions['monthly_budget'] = state.revisions.get('monthly_budget', 0) + 1
                has_budget = True
            elif re.match(r'^(?:мой\s+)?бюджет\b', part):
                missing_budget = ('при подключении' if re.search(r'сегодня|при подключении', part) else 'в месяц')
            elif part in ('нет', 'ой', 'стоп'):
                continue
            elif part:
                address_parts.append(part)
        if has_budget:
            address_parts = [
                part for part in address_parts
                if not re.search(r'\b(?:дорого|договор(?:иться|имся)?|дешевле|можем)\b', part)
            ]
        phrase = ' '.join(address_parts)
        if state.address and not (has_budget or missing_budget):
            house, suffix = DemoAddressAdapter.split_house(phrase)
            if house == state.address.house and not suffix:
                # The caller can repeat only the house after a complete, already resolved address.
                phrase = Consultation.describe(state.address).casefold().replace(',', '')
        return phrase, has_budget, missing_budget

    def _address_query(self, phrase):
        phrase = re.sub(r'^(?:нет|стоп|ой)\s+', '', phrase)
        phrase = re.sub(r'\b(первый|второй)\s+корпус\b|(?<=\d\s)(\d+)\s+корпус$',
                        lambda match: f'корпус {match[1] or match[2]}', phrase)
        if correction := _ADDRESS_CORRECTION.search(phrase):
            street, detail = self.addresses.split_street(phrase[:correction.start()].rstrip(' ,.'))
            house, _ = self.addresses.split_house(detail)
            if house:
                phrase = ' '.join(part for part in (street, f'дом {house}', correction['component']) if part)
        if self.pending_house:
            street, detail = self.addresses.split_street(phrase)
            if street and not detail:
                return f'{street} {self.pending_house}'
            if re.fullmatch(r'(?:корпус|строение|литера|дробь)\s+\w+', phrase):
                house, _ = self.addresses.split_house(self.pending_house)
                return f'дом {house} {phrase}'
        if re.match(r'^(?:корпус|литера|строение|дробь)\b', phrase) and self.base:
            return f'{self.base} {phrase}'
        if self.base and phrase.startswith('дом '):
            # A house correction keeps the street and supersedes the old building components.
            street, _ = self.addresses.split_street(self.base)
            if street:
                return f'{street} {phrase}'
        if self.pending_street:
            house, suffix = self.addresses.split_house(phrase)
            if house:
                component = self.pending_component if not suffix else ''
                return f'{self.pending_street} {phrase} {component}'.strip()
        return phrase

    async def _resolve(self, phrase):
        return await self.addresses.resolve_address(self._address_query(phrase))

    def _request(self, state, address):
        return QuoteRequest(house_id=address.house_id, on_date=state.on_date or date.fromisoformat(self.quotes.version), catalog_version=self.quotes.version, budget_today=state.budget_today, monthly_budget=state.monthly_budget, needs=state.needs)

    def _household_needs(self, state, text):
        phrase, needs = split_household_needs(text, self.addresses.split_street)
        for need in needs:
            if need not in state.needs:
                state.needs.append(need)
                state.revisions['needs'] = state.revisions.get('needs', 0) + 1
        return phrase, bool(needs)

    async def partial(self, state, text):
        if self.reads.mode == 'sequential':
            return
        draft = state.model_copy(deep=True)
        text, _ = self._household_needs(draft, text)
        phrase, _, _ = self._parse(draft, text)
        result = await self._resolve(phrase) if phrase else None
        self.prepared = (phrase, self.base, result)
        address = result.address if result and result.status == 'resolved' else (draft.address if not phrase else None)
        self.reads.partial(self._request(draft, address) if address else None)

    async def equipment_reply(self, state, phrase):
        phrase = phrase.casefold().strip()
        equipment_named = _ROUTER.search(phrase)
        if not self.discussing_equipment:
            self.presented_equipment = ()
            if equipment_named:  # New equipment enquiry; never reuse a stale selection.
                self.selected_equipment = None
        intent = await classify_equipment(phrase) if self.presented_equipment else 'unknown'
        if self.discussing_equipment and re.fullmatch(r'я понял[аи]?[.! ]*', phrase):
            self.lookup_trace['equipment'] = {'intent': 'acknowledgement'}
            return 'Хорошо, я слушаю.'
        if (self.presented_equipment and re.fullmatch(
                r'(?:а )?(?:это )?(?:разово|разовая оплата|разовый плат[её]ж)(?: или (?:в месяц|ежемесячно))?[?.! ]*', phrase)):
            model = self.selected_equipment
            self.proposed_action = None
            self.lookup_trace['equipment'] = {'source': 'fixtures/equipment.json', 'selected': model}
            if model is None:
                return 'За любой из этих роутеров платите один раз.'
            return f'За этот роутер — {model["price_rub"]} рублей один раз.'
        internet_bill = re.search(r'\b(?:тариф\w*|абонентск\w*|интернет\w*|в месяц|подключени\w*)\b', phrase)
        followup = self.discussing_equipment and not internet_bill and (
            _ROUTER_FOLLOWUP.search(phrase) or _PRICE_QUESTION.search(phrase)
            or intent != 'unknown' or _EQUIPMENT_OPTION.search(phrase) or _EQUIPMENT_ACTION.search(phrase)
        )
        if not equipment_named and not followup:
            if internet_bill:
                self.discussing_equipment = False
            return None
        self.discussing_equipment = True
        self.proposed_action = None
        if re.search(r'гаранти|доставк|рассрочк|аренд|наличи|совместим|разъ[её]м|keenetic|tp[ -]?link|asus|xiaomi|кин[еэ]тик', phrase):
            # This handoff concerns the question, not an earlier model selection.
            self.selected_equipment = None
            self.proposed_action = 'handoff'
            return 'В моём справочнике такой информации о роутере нет. Передать ваш вопрос специалисту?'
        if (re.search(r'\b(?:свой|собственный)\b', phrase) and state.active_offer
                and 'собственный роутер' in state.active_offer.conditions):
            return 'Да, по этому предложению можно использовать свой роутер. Если назовёте модель, вопрос о совместимости можно передать специалисту.'
        if (re.search(r'входит|включ[её]н', phrase) and state.active_offer
                and 'собственный роутер' in state.active_offer.conditions):
            return 'Для этого предложения нужен свой роутер. Я могу назвать цены на оборудование отдельно.'
        self.lookup_trace['equipment'] = {'source': 'fixtures/equipment.json', 'result': _EQUIPMENT}
        choices = {0 if m[0].startswith(('перв', '1', 'базов')) else 1
                   for m in _EQUIPMENT_OPTION.finditer(phrase)}
        self.lookup_trace['equipment']['intent'] = intent
        index = {'first': 0, 'second': 1}.get(intent)
        if index is not None and index < len(self.presented_equipment):
            model = self.presented_equipment[index]
        else:
            model = next((row for row in self.presented_equipment if row['id'] == intent), None)
        if model is not None:
            self.selected_equipment = model
            self.lookup_trace['equipment']['selected'] = model
            if (state.address and state.active_offer and not state.pending_clarification
                    and self.coverage_status == 'available'):
                self.proposed_action = 'order'
                return self.order_prompt(state, model)
            self.proposed_action = 'handoff'
            return (f'Выбрали {model["name"]} за {model["price_rub"]} рублей. '
                    'Передать специалисту запрос по этой модели?')
        if (self.presented_equipment and len(choices) == 1 and _EQUIPMENT_QUESTION.search(phrase)
                and not re.search(r'разниц|чем|лучше', phrase)):
            model = self.presented_equipment[next(iter(choices))]
            return f'{model["name"]} стоит {model["price_rub"]} рублей разово.'
        if self.selected_equipment and _PRICE_QUESTION.search(phrase):
            model = self.selected_equipment
            return f'Выбранный {model["name"]} стоит {model["price_rub"]} рублей разово.'
        if (self.presented_equipment and intent == 'unknown' and _EQUIPMENT_ACTION.search(phrase)
                and '?' not in phrase and not (_EQUIPMENT_QUESTION.search(phrase) or _PRICE_QUESTION.search(phrase))
                and not re.search(r'отлича|расскаж|узнать|входит|включ[её]н', phrase)):
            suggestion = await gemini.classify_equipment_intent(phrase)
            ordinal = {'first': 'первый', 'second': 'второй'}.get(suggestion)
            if ordinal:
                return f'Вы имеете в виду {ordinal} вариант? Скажите: «беру {ordinal}».'
        self.presented_equipment = tuple(_EQUIPMENT)
        if re.search(r'разниц|отлича', phrase):
            return '. '.join(f'{row["name"]} {row["description"]}' for row in _EQUIPMENT) + '.'
        offers = ', '.join(f'{row["name"]} — {row["price_rub"]} рублей' for row in _EQUIPMENT)
        return f'Есть два роутера: {offers}. За роутер платите один раз.'

    async def respond(self, state: SessionState, text: str) -> str:
        self.needs_rephrase = False
        equipment_text = text  # Keep punctuation and spoken self-corrections for equipment selection.
        text = text.strip(' .!?')
        greeting = _GREETING.match(text)
        while match := _GREETING.match(text):
            text = text[match.end():]
        spoken = text.casefold()
        if self.awaiting_budget and re.fullmatch(r'\d+(?: рублей| рубля| руб)?', text, re.IGNORECASE):
            text = f'до {text} {self.awaiting_budget}'
        text, household = self._household_needs(state, text)
        phrase, has_budget, missing_budget = self._parse(state, text)
        if self.pending_street:
            phrase = re.sub(r'^(?:dom|дом)\s*(?=\d)', 'дом ', phrase)
        if has_budget:
            self.awaiting_budget = None
        missing_budget = missing_budget or self.awaiting_budget
        prepared, self.prepared = self.prepared, None
        self.proposed_action = None  # Only an actual invitation on this turn is confirmable.
        self.unresolved_address = None
        self.lookup_trace = {}
        if household or has_budget or missing_budget:
            self.presented_tariffs = ()
        tariff_context = not self.discussing_equipment or 'тариф' in phrase
        compare = bool(tariff_context and not _ROUTER.search(phrase) and _COMPARE_TARIFFS.search(phrase))
        choice_text = ' '.join(re.sub(r'[,!.…]+', ' ', equipment_text.casefold()).split())
        if self.presented_tariffs and tariff_context:
            choice_text = re.sub(r'\b([12])(?:[-‑–]?(?:й|ый|ой))?\b',
                                 lambda match: 'первый' if match[1] == '1' else 'второй', choice_text)
        choice_text = re.sub(r'\bне (?:беру|бер[её]м|хочу|хотим) ', 'не ', choice_text)
        choice = _TARIFF_CHOICE.fullmatch(choice_text)
        if choice and not re.search(_TARIFF_FEATURE, choice['description']):
            choice = None
        if choice and 'тариф' in phrase and not self.presented_tariffs:
            compare = True  # Establish the numbered options before an ordinal can select one.
        if (self.presented_tariffs and self.coverage_status == 'available' and state.address
                and not state.pending_clarification and tariff_context):
            if choice:
                matching = self.match_tariffs(self.presented_tariffs, choice['description'])
                if len(matching) != 1:
                    state.active_offer = None
                    return self.tariff_choice_prompt(self.presented_tariffs)
                state.active_offer = matching[0]
                self.discussing_equipment = False
                self.proposed_action = 'order'
                return self.order_prompt(state)
            if not state.active_offer and (re.search(r'\b(?:акци\w*|скидк\w*|потом|платить)\b', phrase)
                                           or _PRICE_QUESTION.search(phrase)) and not _ADDRESS_WORDS.search(phrase):
                if _AFTER_PROMO.search(phrase):
                    return self.tariff_choice_prompt(self.presented_tariffs, with_prices=True)
                return self.compare_tariffs(state, self.presented_tariffs)
        if compare:
            self.comparison_requested = True
        if household or compare:
            street, _ = self.addresses.split_street(phrase)
            if not street and not _ADDRESS_WORDS.search(phrase) and not re.match(r'^\d+', phrase):
                phrase = ''
            if not state.address and not phrase:
                if self.pending_street:
                    return f'Улицу помню — {self.pending_street}. Какой номер дома?'
                return 'Чтобы подобрать тариф, назовите улицу, дом и корпус, если он есть.'
        if self.pending_street and _HOUSE_UNKNOWN.fullmatch(spoken):
            street = self.pending_street
            return f'{street[0].upper() + street[1:]} у меня уже есть. Когда узнаете номер дома, назовите его, и я проверю подключение.'
        if phrase in {'как дела', 'как у тебя дела', 'как у вас дела'}:
            return 'Всё хорошо, спасибо! Чем могу помочь с интернетом?'
        if phrase in {'меня слышно', 'вы меня слышите', 'ты меня слышишь', 'слышно меня'}:
            return 'Да, я вас слышу. Чем могу помочь с интернетом?'
        if greeting and not phrase and not (has_budget or household or compare):
            return ('Да, я вас слышу. Чем могу помочь?' if greeting[1].casefold() in {'алло', 'алё'}
                    else 'Здравствуйте! Чем могу помочь?')
        if phrase in {'окей', 'okay', 'ok', 'хорошо'} and not has_budget:
            return 'Хорошо, я слушаю.'
        if phrase in {'ой', 'о', 'oh', 'ага'} and not has_budget:
            return 'Да, слушаю вас.'
        if (not state.address and _CONNECTION_INTENT.search(spoken)
                and re.search(r'\bинтернет\w*\b', spoken) and not _ADDRESS_WORDS.search(spoken)
                and not re.search(r'\bне\s+(?:хоч\w*|нуж\w*|подключить|провести)', spoken)):
            self.connection_requested = True
            welcome = 'Здравствуйте! ' if greeting else ''
            if self.pending_house:
                return f'{welcome}Проверю подключение. Дом и корпус я записала, подскажите улицу.'
            return f'{welcome}Проверю, можно ли подключить интернет у вас дома. Назовите улицу и номер дома.'
        if phrase in {'интернет', 'интернета', 'про интернет'} and not state.address and not self.pending_house:
            if self.connection_requested:
                return 'Да, про домашний интернет. Чтобы проверить подключение, подскажите адрес.'
            return 'Понял, речь про интернет. Хотите подключить его дома или нужна помощь с текущим подключением?'
        if re.search(r'\b(?:акци\w*|скидк\w*)\b', phrase) and not re.search(r'\bпосле (?:акции|скидки)\b', phrase):
            if not state.address:
                if self.pending_street:
                    return ('Помогу с акциями. Улицу уже записала. Подскажите номер дома, '
                            'и я проверю, какая скидка есть и сколько будет стоить потом.')
                return ('Помогу разобраться с акциями. Проверю, какие действуют по вашему адресу, '
                        'сколько длится скидка и какая цена будет потом. Назовите улицу и номер дома.')
            offer = state.active_offer
            if offer and offer.periods[0].months:
                first, last = offer.periods[0], offer.periods[-1]
                return (f'{first.monthly_price} рублей в месяц в течение {first.months} месяцев. '
                        f'Затем {last.monthly_price} рублей в месяц.')
            if self.coverage_status == 'available':
                return 'По вашему адресу доступен тариф без акции. Могу рассказать, сколько стоит подключение.'
            if self.coverage_status == 'unavailable':
                return 'По этому адресу подключение недоступно, поэтому акцию предложить не могу. Проверить другой адрес?'
            return 'По этому адресу ещё нужно проверить подключение. После проверки сможем уточнить акции.'
        if re.search(r'\bчто (?:вы|ты) (?:можете|умеете|можешь|умеешь)\b', phrase):
            return 'Могу подсказать условия подключения, объяснить цену и помочь оставить заявку. Что вас интересует?'
        if phrase == 'хочу узнать тарифы' and not state.address:
            return 'Подскажу. По какому адресу вы хотите подключить интернет?'
        if not state.address and re.search(r'\b(?:нужен|нужна|хочу) (?:домашний )?интернет\b|\bинтернет (?:домой|в квартиру|для работы)\b', phrase):
            if not re.search(r'\b(?:улица|дом|корпус|учебная|учебной)\b', phrase):
                return 'Конечно. Сначала проверю, что есть по вашему адресу. Назовите улицу и номер дома.'
        if phrase in {'второй', 'нет второй'} and self.base and not self.discussing_equipment:
            self.presented_tariffs = ()
            state.pending_clarification = 'corpus_2'
            state.active_offer = None
            self.reads.invalidate()
            return f'Вы имеете в виду корпус два по адресу {self.base}?'
        if state.pending_clarification and text.strip(' .!?').casefold() == 'нет':
            state.pending_clarification = 'building_component'
            return 'Тогда уточните обозначение дома: корпус, строение или дробь и номер.'
        if state.pending_clarification == 'corpus_2' and phrase == 'да':
            phrase = 'корпус два'
        if re.search(r'\b(?:нет (?:своего |собственного )?роутера|роутера (?:у меня )?нет)\b', phrase):
            if 'роутер' not in state.needs:
                state.needs.append('роутер')
                state.revisions['needs'] = state.revisions.get('needs', 0) + 1
            self.presented_tariffs = ()
            state.active_offer = None
            self.reads.invalidate()
            return 'Для этого предложения нужен собственный роутер. Условия предоставления роутера не подтверждены, заявку не оформляю.'
        total_question = (state.address is not None and _PRICE_QUESTION.search(phrase)
                          and re.search(r'\b(?:вс[её]|всего|итого|целиком)\b', phrase)
                          and not re.search(r'\b(?:в месяц|ежемесячно|после акции)\b', phrase))
        if (not total_question and not re.search(r'\b(?:корпус|строение|литера|дробь|улица|дом\s+\d)\b', phrase)
                and (equipment := await self.equipment_reply(state, equipment_text))):
            return equipment
        if state.active_offer and re.fullmatch(r'(?:а )?(?:можно|расскажите) подробнее', phrase):
            return self.tariff_summary(state.active_offer)
        if _SPEED_QUESTION.fullmatch(phrase) and not state.pending_clarification:
            if state.active_offer and state.address and self.coverage_status == 'available':
                return f'Для вашего тарифа — {self.speed_description(state.active_offer)}.'
            if self.presented_tariffs and state.address:
                return self.compare_tariffs(state, self.presented_tariffs)
            if not state.address:
                return 'Чтобы проверить доступную скорость, назовите улицу и номер дома.'
            return 'По этому адресу скорость пока не подтверждена.'
        if (state.active_offer and not state.pending_clarification
                and re.fullmatch(r'(?:а )?(?:какой(?: у меня| там| будет)? тариф|какая(?: будет)? скорость|'
                                 r'какой тариф (?:у меня|доступен|вы оформили)|что за тариф)', phrase)):
            return self.tariff_summary(state.active_offer)
        if (re.search(r'\bпосле (?:акции|скидки)\b', phrase)
                or re.fullmatch(r'(?:а )?сколько (?:будет )?потом', phrase)):
            if self.coverage_status == 'unknown' and state.address and not state.pending_clarification:
                self.proposed_action = 'coverage_request'
                return f'{self.describe(state.address)}: цена не подтверждена. Отправить запрос на проверку дома?'
            offer = state.active_offer
            if not offer or not state.address or offer.house_id != state.address.house_id:
                return 'Для этого дома подтверждённой цены нет.'
            price = offer.periods[-1].monthly_price
            if len(offer.periods) == 1:
                return f'У этого тарифа нет акции: ежемесячная цена {price} рублей.'
            return f'После акции цена {price} рублей в месяц.'
        if _PRICE_QUESTION.search(phrase) and not re.search(r'\b(?:корпус|дробь|строение|литера|дом)\s+\d', phrase):
            if not state.address:
                return 'Цена зависит от адреса. Назовите улицу, дом и корпус, если он есть.'
            if self.coverage_status == 'unavailable' and not state.pending_clarification:
                return f'{self.describe(state.address)}: мы пока не подключаем этот дом, поэтому тариф назвать не могу.'
            if (not state.active_offer or state.active_offer.house_id != state.address.house_id
                    or state.pending_clarification):
                return f'{self.describe(state.address)}: по этому дому пока нет подтверждённой цены.'
            if re.search(r'дешевле|подешевле', phrase):
                return 'Какую сумму хотите платить в месяц? Посмотрю, что есть в этом бюджете.'
            offer = state.active_offer
            fees = sum(offer.mandatory_charges.values())
            if total_question:
                total = offer.advance + fees
                periods = ', затем '.join(f'{p.monthly_price} рублей в месяц' +
                    (f' первые {p.months} месяцев' if p.months else '') for p in offer.periods)
                answer = f'При подключении — {total} рублей, из них {offer.advance} рублей на счёт. Тариф — {periods}.'
                model = self.selected_equipment
                if model and not any(offer.mandatory_charges.get(k) for k in ('equipment', 'router')):
                    answer += (f' Выбранный роутер отдельно — {model["price_rub"]} рублей разово. '
                               f'Если берёте его, при подключении всего {total + model["price_rub"]} рублей.')
                return answer
            if re.search(r'подключени|сегодня|внести|сразу', phrase):
                return f'При подключении нужно внести {offer.advance + fees} рублей.'
            price = offer.periods[-1].monthly_price
            return (f'После акции цена {price} рублей в месяц.' if offer.periods[0].months
                    else f'{price} рублей в месяц.')
        if state.pending_clarification and not phrase:
            return 'Уточните корпус, строение или дробь и номер.'
        if phrase:
            query = self._address_query(phrase)
            street, detail = self.addresses.split_street(query)
            looks_like_address = street is not None or bool(re.search(
                r'^(?:(?:нет|ой|стоп)\s+)?(?:\d|восемнадцать|улица\b|дом\b|корпус\b|строение\b|литера\b|дробь\b)|\bдом\s+\d+', phrase
            ))
            if not looks_like_address:
                if self.pending_house:
                    return 'Дом и корпус я записала. Как называется улица?'
                if self.pending_street:
                    return f'Улицу помню — {self.pending_street}. Подскажите номер дома?'
                if state.pending_clarification:
                    return 'Подскажите, какой у дома корпус, строение или дробь?'
                self.needs_rephrase = True
                self.unrecognized_turns += 1
                if self.unrecognized_turns == 1:
                    return 'Не совсем поняла вопрос. Можете сказать чуть иначе?'
                return ('Что хотите узнать по этому адресу — цену, скорость или условия подключения?' if state.address
                        else 'Вы хотите подключить интернет или у вас вопрос по уже подключённому?')
            self.unrecognized_turns = 0
            self.discussing_equipment = False
            self.presented_tariffs = ()
            result = prepared[2] if prepared and prepared[:2] == (phrase, self.base) else await self._resolve(phrase)
            self.lookup_trace['address'] = {'query': query, 'result': result.model_dump(mode='json')}
            self.pending_street = None
            self.pending_component = ''
            self.pending_house = None
            state.pending_clarification = None
            if result.status != 'resolved':
                self.reads.invalidate()
            state.active_offer = None
            state.pending_confirmation = None
            state.revisions['address'] = state.revisions.get('address', 0) + 1
            state.address = None
            self.base = ''
            self.coverage_status = None
            if result.status == 'needs_clarification':
                first = result.building_candidates[0]
                self.base = f'{first.street} {first.house}'
                return f'Для адреса {self.base} есть несколько вариантов. Какой корпус, строение или дробь указать?'
            if result.status != 'resolved':
                if result.status == 'error':
                    return 'Справочник сейчас не отвечает. Давайте попробуем ещё раз.'
                house, suffix = self.addresses.split_house(detail)
                building = self.addresses.building_parts(detail)
                if not street and building:
                    self.pending_house = f'дом {house}{suffix}'
                    return f'Записал: {self.pending_house}. Как называется улица?'
                self.pending_street = street
                if street and house is None:
                    component = re.search(r'\b(?:корпус|строение|литера|дробь)\s+[\w]+\s*$', detail)
                    self.pending_component = component[0] if component else ''
                    heard = f'{street}, {self.pending_component}' if self.pending_component else street
                    return f'Я услышал: {heard}. Какой номер дома?'
                if street and building:
                    self.unresolved_address = query
                    self.proposed_action = 'coverage_request'
                    return (f'Не нашла точный адрес «{query}» в каталоге. '
                            'Отправить его специалисту на ручную проверку?')
                if house:
                    return 'Какой именно номер дома нужно проверить? Если есть корпус, назовите и его.'
                return ('Не удалось найти этот дом. Уточните номер дома и корпус, пожалуйста.' if street
                        else 'Не удалось найти адрес. Можете повторить название улицы по буквам или назвать её целиком?')
            state.address = result.address
            self.base = f'{result.address.street} {result.address.house}'
        elif not (has_budget or missing_budget or household or compare):
            if state.address:
                return 'Адрес у меня есть. Вас интересует цена, скорость или условия подключения?'
            return 'Подскажу. По какому адресу вы хотите подключить интернет?'
        if missing_budget:
            self.awaiting_budget = missing_budget
            state.active_offer = None
            return f'Назовите сумму ещё раз. Сколько готовы платить {missing_budget}?'
        if not state.address:
            return 'Бюджет учтён. Назовите адрес подключения.'
        address = state.address
        request = self._request(state, address)
        coverage, options = await self.reads.final(request)
        self.lookup_trace['coverage'] = {'house_id': address.house_id, 'status': coverage.status}
        if options is not None:
            self.lookup_trace['quote'] = {'request': request.model_dump(mode='json'),
                                          'result': options.model_dump(mode='json')}
        self.coverage_status = coverage.status
        description = self.describe(address)
        if self.coverage_status == 'unknown':
            self.proposed_action = 'coverage_request'
            return f'{description}. По этому дому пока нет данных о подключении. Отправить запрос на проверку дома?'
        if self.coverage_status == 'unavailable':
            return f'{description}: пока не можем подключить этот дом. Заявку не создаю.'
        if self.coverage_status == 'error':
            self.proposed_action = 'handoff'
            return f'{description}: проверка сейчас недоступна. Передать вопрос специалисту?'
        assert options is not None  # available coverage always joins the matching quote
        if isinstance(options, NoOffer):
            state.active_offer = None
            return options.reason
        requested = self.comparison_requested
        self.comparison_requested = False
        previous = state.active_offer if has_budget or (household and GAMING in state.needs) else None
        retained = next((o for o in options.offers if previous and o.offer_id == previous.offer_id), None)
        if not retained and len(options.offers) == 2 and (requested or DUAL_CALLS in state.needs or REMOTE_WORK in state.needs):
            self.presented_tariffs = tuple(options.offers)
            state.active_offer = None
            self.discussing_equipment = False
            return self.compare_tariffs(state, self.presented_tariffs)
        state.active_offer = retained or options.offers[0]
        if choice and not self.match_tariffs(options.offers, choice['description']):
            return f'По этому адресу и бюджету подтверждён только один тариф. {self.tariff_summary(options.offers[0])}'
        self.proposed_action = 'order'
        prompt = self.order_prompt(state)
        if household and GAMING in state.needs:
            prompt = self.usage_advice(state) + ' ' + prompt
        if previous and not retained:
            return 'Ранее выбранный тариф превышает новый бюджет. ' + prompt
        return prompt

    @staticmethod
    def match_tariffs(offers, description):
        """Honor every stated feature. A rejection alone is not a selection."""
        if ' или ' in description:
            return []
        matched = list(offers)
        positive = False
        for clause in re.split(r' (?:а|но) ', description):
            negative = bool(re.search(r'\bне\b', clause))
            features = re.findall(_TARIFF_FEATURE, clause)
            if not features:
                return []
            positive |= not negative
            subset = list(offers)
            for feature in features:
                if feature in ('первый', 'второй'):
                    index = 0 if feature == 'первый' else 1
                    subset = [o for o in subset if o in offers[index:index + 1]]
                else:
                    wants_promo = feature not in ('без акции', 'без скидки', 'обычный')
                    subset = [o for o in subset if bool(o.periods[0].months) == wants_promo]
            matched = [o for o in matched if (o in subset) != negative]
        return matched if positive else []

    def price_evidence(self, reply, selected):
        if self.priced_comparison and self.priced_comparison == (reply, self.presented_tariffs):
            options = [dict(offer.model_dump(mode='json'), name=self.quotes.offers[offer.offer_id]['name'])
                       for offer in self.presented_tariffs]
            return 'tariffs_compared', options
        return 'offer_verified', selected

    def tariff_choice_prompt(self, offers, *, with_prices=False):
        parts = []
        for label, offer in zip(('Первый', 'Второй'), offers):
            promo = bool(offer.periods[0].months)
            if with_prices:
                when = 'после акции' if promo else 'без акции'
                parts.append(f'{label} — {offer.periods[-1].monthly_price} рублей в месяц {when}.')
            else:
                parts.append(f'{label} — {"со скидкой" if promo else "без акции"}.')
        reply = ' '.join(parts) + ' Какой тариф выбираете?'
        if with_prices:
            self.priced_comparison = (reply, tuple(offers))
        return reply

    def compare_tariffs(self, state, offers):
        descriptions = []
        for label, offer in zip(('Первый', 'Второй'), offers):
            name = self.quotes.offers[offer.offer_id]['name']
            prices = ', затем '.join(
                f'{p.monthly_price} рублей в месяц' + (f' в течение {p.months} месяцев' if p.months else '')
                for p in offer.periods
            )
            speed = self.speed_description(offer)
            descriptions.append(f'{label} — {name}, {speed}, {prices}.')
        guidance = ''
        if DUAL_CALLS in state.needs or REMOTE_WORK in state.needs:
            cost_reason = (' Он дешевле при ежемесячной оплате.' if
                           offers[0].periods[-1].monthly_price < offers[1].periods[-1].monthly_price else '')
            guidance = (f' Для работы вдвоём я бы начала с первого тарифа.{cost_reason} '
                        'При двух видеозвонках важны также скорость отдачи и качество Wi-Fi.')
        reply = f'{self.describe(state.address)}. {" ".join(descriptions)}{guidance} Какой тариф выбираете?'
        self.priced_comparison = (reply, tuple(offers))
        return reply

    @staticmethod
    def usage_advice(state):
        if GAMING in state.needs:
            return 'Для онлайн-игр важна задержка до игрового сервера. По кабелю связь обычно стабильнее.'
        return 'Учёл ваши пожелания к интернету.'

    def speed_description(self, offer):
        speeds = self.quotes.offers[offer.offer_id].get('speed_options_mbps', [])
        if len(speeds) > 1:
            choices = ' или '.join(map(str, speeds))
            return f'{choices} мегабит в секунду в зависимости от технологии дома'
        return f'до {speeds[0]} мегабит в секунду' if speeds else 'скорость уточнит специалист'

    def order_prompt(self, state, model=None):
        offer = state.active_offer
        fees = sum(offer.mandatory_charges.values())
        if fees:
            upfront = (f'При подключении нужно внести {offer.advance + fees} рублей. '
                       f'Из них {offer.advance} рублей пойдут на счёт. Обязательные доплаты — {fees} рублей. ')
        else:
            upfront = f'При подключении нужно внести {offer.advance} рублей на счёт. Обязательных доплат нет. '
        equipment = ('Для этого варианта понадобится свой роутер. ' if 'собственный роутер' in offer.conditions
                     else f'{offer.conditions} ' if offer.conditions else '')
        intro = f'Отлично, адрес проверен. {self.describe(state.address)}. '
        if model:
            intro = (f'Хорошо, отмечу {model["name"]} за {model["price_rub"]} рублей разово. '
                     'Совместимость уточнит специалист. ')
            equipment = ''
            upfront = upfront.replace('Обязательных доплат нет.', 'По тарифу обязательных доплат нет.')
        return f'{intro}{self.tariff_summary(offer)} {upfront}{equipment}Оформить заявку?'

    def tariff_summary(self, offer):
        tariff = self.quotes.offers[offer.offer_id]
        spoken_tariff = f'вариант {tariff["name"]} — {self.speed_description(offer)}'
        prices = '. Затем '.join(f'{period.monthly_price} рублей в месяц' +
                                 (f' в течение {period.months} месяцев' if period.months else '') for period in offer.periods)
        return f'Доступен {spoken_tariff}. Далее {prices}.'

    @staticmethod
    def describe(address: Address) -> str:
        street = address.street[0].upper() + address.street[1:]
        parts = [('корпус', address.corpus), ('дробь', address.fraction),
                 ('строение', address.structure), ('литера', address.letter)]
        return ', '.join([street, f'дом {address.house}'] + [f'{label} {value}' for label, value in parts if value])
