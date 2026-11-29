"""Synthetic callers. The device feeds only ElevenLabs PCM into the consultation."""
PHONE = 'Восемь, девять, ноль, ноль, один, два, три, четыре, пять, шесть, семь.'
FIRST_SEVEN = 'Восемь, девятьсот, сто двадцать три.'
LAST_FOUR = 'Четыре, пять, шесть, семь.'
GOODBYE = 'Спасибо, до свидания.'
AGREE = 'Да, давайте оформим заявку.'
CONFIRM = 'Да, номер верный.'
CASES = {
    'family': [
        'Мы с мужем работаем из дома, у нас видеозвонки одновременно. Улица Пушкина, дом двенадцать, корпус тринадцать.',
        'Сколько будем платить после акции?',
        'Берём первый тариф со скидкой.',
        AGREE, PHONE, CONFIRM, GOODBYE,
    ],
    'move': [
        'Хочу провести интернет в квартиру. Учебная улица, дом восемнадцать, корпус один.',
        'Ой, секунду. Я переезжаю. Правильный корпус второй.',
        'Повторите, пожалуйста, какой адрес будут проверять?',
        'Да, отправьте запрос на проверку адреса.', GOODBYE,
    ],
    'correction': [
        'Добрый день. Улица Пушкина, дом двадцать два. Мне нужен интернет в квартиру.',
        'Я ошибся, дом двадцать один. Улица та же.',
        'А какая скорость будет по этому адресу?',
        'Чем отличается пинг от скорости интернета?',
        AGREE, PHONE, CONFIRM, GOODBYE,
    ],
}
SPEAKERS = {'caller': 'JBFqnCBsd6RMkjVDRZzb', 'agent': 'EXAVITQu4vr4xnSDxMaL'}
MODELS = {'turbo': 'eleven-v4-turbo', 'flash': 'eleven-flash-v2.5'}
EXPECTED = {'family': ('order', 'demo-pushkina-12-k13', 'demo-promo-400'),
            'move': ('coverage_request', 'uchebnaya-18-k2', None),
            'correction': ('order', 'demo-1-21', 't-400-500-monthly')}
