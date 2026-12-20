"""Сценарий 2 (ФТ-2): синхронизация клиентов и контрагентов из «1С».

Запуск синхронизации из главной базы «1С:Предприятие»: клиенты
загружаются из Catalog_Организации, контрагенты — из
Catalog_Контрагенты. Проверяется появление записей, признак удаления
(DeletionMark) и отсутствие дублирования при повторном запуске.
"""
import re
from datetime import date

from engine.models import Client, Contract, Contractor, OneCSetting, db
from engine.secret_storage import decrypt_secret, is_encrypted
from engine.sync import sync_clients
from tests.base import (EMAILS, Steps, create_scenario_app, fake_1c,
                        login, seed_users)

FT = 'ФТ-2'
TITLE = 'Синхронизация клиентов и контрагентов из базы 1С:Предприятие'
DESCRIPTION = ('Запуск синхронизации из главной базы «1С:Предприятие»: '
               'клиенты из Catalog_Организации, контрагенты из '
               'Catalog_Контрагенты. Результат: записи созданы, признак '
               'удаления учтён, дублирование отсутствует.')

ALPHA_KEY = '11111111-1111-1111-1111-111111111111'
BETA_KEY = '22222222-2222-2222-2222-222222222222'
GAMMA_KEY = '33333333-3333-3333-3333-333333333333'
DELETED_KEY = '44444444-4444-4444-4444-444444444444'
ALPHA_CONTRACTOR_KEY = 'aaaaaaaa-1111-1111-1111-111111111111'

# Catalog_Организации: Ref_Key, Наименование, ИНН, DeletionMark.
ORGANIZATIONS = [
    {'Ref_Key': ALPHA_KEY, 'Наименование': 'ООО «Альфа-Тест»',
     'ИНН': '7701111111', 'DeletionMark': False},
    {'Ref_Key': BETA_KEY, 'Наименование': 'ООО «Бета-Тест»',
     'ИНН': '7702222222', 'DeletionMark': False},
    {'Ref_Key': GAMMA_KEY, 'Наименование': 'ИП Гамма-Тест',
     'ИНН': '770333333333', 'DeletionMark': 0},
    {'Ref_Key': DELETED_KEY, 'Наименование': 'ООО «Помечена на удаление в 1С»',
     'ИНН': '7704444444', 'DeletionMark': True},
]

# Catalog_Контрагенты: Ref_Key, НаименованиеПолное, ИНН, КПП, DeletionMark.
# Description в 1С есть, но система его больше не запрашивает и не сохраняет.
CONTRACTORS = [
    {'Ref_Key': 'aaaaaaaa-1111-1111-1111-111111111111',
     'НаименованиеПолное': 'ООО «Альфа-Тест»', 'ИНН': '7701111111',
     'КПП': '770101001', 'Description': 'Основной контрагент',
     'DeletionMark': False},
    {'Ref_Key': 'bbbbbbbb-2222-2222-2222-222222222222',
     'НаименованиеПолное': 'ООО «Бета-Тест»', 'ИНН': '7702222222',
     'КПП': '770201001', 'Description': '',
     'DeletionMark': True},
]


def run():
    app = create_scenario_app()
    steps = Steps()
    seed_users(app)

    with app.app_context():
        db.session.add(OneCSetting(
            id=1,
            odata_url='http://test-1c.local/odata/standard.odata/',
            username='odata', password='secret'))
        db.session.commit()

    # --- Шаг 1. Запуск синхронизации из веб-интерфейса ---------------
    web = app.test_client()
    login(web, EMAILS['admin'])
    with fake_1c(organizations=ORGANIZATIONS, contractors=CONTRACTORS):
        resp = web.post('/bases/sync', follow_redirects=True)
    steps.check(resp.status_code == 200,
                'Запуск синхронизации из веб-интерфейса',
                'команда выполнена, открыта страница «1С База»',
                f'HTTP {resp.status_code}')

    # --- Шаг 2. Клиенты появились в реестре --------------------------
    with app.app_context():
        total = Client.query.count()
        alpha = Client.query.filter_by(inn='7701111111').first()
        alpha_id = alpha.id if alpha else None
        deleted = Client.query.filter_by(inn='7704444444').first()
    steps.check(total == 4,
                'Организации перенесены в реестр клиентов',
                '4 клиента из Catalog_Организации',
                f'в реестре {total} клиентов')
    steps.check(alpha is not None and alpha.name == 'ООО «Альфа-Тест»'
                and alpha.external_ref == ALPHA_KEY,
                'Реквизиты клиента перенесены из «1С»',
                'наименование, ИНН и внешняя ссылка соответствуют данным 1С',
                (f'«Альфа-Тест»: {alpha.name}, ИНН {alpha.inn}, '
                 f'Ref {alpha.external_ref}'
                 if alpha else 'клиент с ИНН 7701111111 не найден'))
    steps.check(deleted is not None and deleted.status == 'archived',
                'DeletionMark = 1 переводит клиента в архив',
                'организация, помеченная на удаление, получает статус «архивный»',
                (f'статус: {deleted.status}'
                 if deleted else 'организация с ИНН 7704444444 не найдена'))

    # --- Шаг 3. Контрагенты загружены в отдельный справочник ----------
    with app.app_context():
        contractors_total = Contractor.query.count()
        alpha_contractor = Contractor.query.filter_by(
            inn='7701111111').first()
        beta_contractor = Contractor.query.filter_by(
            inn='7702222222').first()
    steps.check(contractors_total == 2,
                'Контрагенты перенесены в справочник',
                '2 контрагента из Catalog_Контрагенты',
                f'в справочнике {contractors_total} контрагентов')
    steps.check(alpha_contractor is not None
                and alpha_contractor.full_name == 'ООО «Альфа-Тест»'
                and alpha_contractor.kpp == '770101001'
                and alpha_contractor.notes == '',
                'Реквизиты контрагента перенесены из «1С»',
                'наименование полное, ИНН и КПП соответствуют 1С; '
                'поле Description не загружается, заметки остаются пустыми',
                (f'{alpha_contractor.full_name}, ИНН {alpha_contractor.inn}, '
                 f'КПП {alpha_contractor.kpp}, заметки «{alpha_contractor.notes}»'
                 if alpha_contractor else 'контрагент не найден'))
    steps.check(alpha_contractor is not None and beta_contractor is not None
                and alpha_contractor.status == 'active'
                and beta_contractor.status == 'archived',
                'DeletionMark = 1 переводит контрагента в архив',
                'контрагент без отметки получает статус «активный», '
                'помеченный на удаление — «архивный»',
                (f'статусы: {alpha_contractor.status}, '
                 f'{beta_contractor.status}'
                 if alpha_contractor and beta_contractor
                 else 'контрагенты не найдены'))

    # --- Шаг 4. Клиенты видны на странице реестра --------------------
    html = web.get('/clients').get_data(as_text=True)
    steps.check('Альфа-Тест' in html and 'Гамма-Тест' in html,
                'Синхронизированные клиенты отображаются в реестре',
                'клиенты из «1С» видны на странице «Клиенты»',
                'клиенты отображаются' if 'Альфа-Тест' in html
                else 'клиенты не отображаются')
    steps.check('>КПП</th>' not in html and 'КПП' in html,
                'В реестре клиентов нет столбца КПП, но поиск по КПП сохранён',
                'столбец КПП убран из таблицы, подсказка поиска упоминает КПП',
                'столбец убран, поиск по КПП сохранён'
                if '>КПП</th>' not in html and 'КПП' in html
                else 'столбец или поиск оформлены неверно')

    # --- Шаг 5. Контрагенты на отдельной странице --------------------
    contractors_html = web.get('/contractors').get_data(as_text=True)
    bases_html = web.get('/bases').get_data(as_text=True)
    steps.check('Альфа-Тест' in contractors_html
                and 'Наименование' in contractors_html
                and 'href="/contractors"' in html,
                'Контрагенты отображаются на отдельной странице',
                'таблица контрагентов доступна в разделе «Контрагенты», '
                'пункт есть в навигации',
                'страница контрагентов и пункт меню доступны'
                if 'Альфа-Тест' in contractors_html
                else 'контрагенты не отображаются')
    steps.check('Наименование' not in bases_html,
                'Таблица контрагентов убрана со страницы «1С База»',
                'на странице настройки остаётся только счётчик контрагентов',
                'таблица перенесена' if 'Наименование' not in bases_html
                else 'таблица всё ещё на странице «1С База»')

    # --- Шаг 5.1. Счётчик клиентов ведёт в реестр ----------------------
    card = re.search(r'<dt class="col-7">Клиентов в реестре</dt>\s*'
                     r'<dd class="col-5 text-end">\s*'
                     r'<a href="/clients">(\d+)</a>\s*</dd>', bases_html)
    registry = re.search(
        r'Клиенты\s*<span class="text-muted">\((\d+)\)</span>', html)
    counter_ok = (card is not None and registry is not None
                  and card.group(1) == registry.group(1))
    steps.check(counter_ok,
                'Счётчик «Клиентов в реестре» ведёт в реестр клиентов',
                'число клиентов в блоке «Состояние синхронизации» — '
                'ссылка на страницу «Клиенты» и совпадает с реестром',
                f'в настройке: {card.group(1) if card else "ссылки нет"}, '
                f'в реестре: {registry.group(1) if registry else "нет"}')

    # --- Шаг 5.2. Поиск по таблице контрагентов ------------------------
    filtered_html = web.get('/contractors',
                            query_string={'q': 'Альфа'}).get_data(as_text=True)
    filter_ok = ('Альфа-Тест' in filtered_html
                 and 'Бета-Тест' not in filtered_html
                 and 'Поиск по таблице' in contractors_html
                 and 'fa-xmark' in contractors_html
                 and 'fa-magnifying-glass' in contractors_html
                 and 'fa-arrow-rotate-left' in contractors_html
                 and 'requestSubmit' not in contractors_html)
    steps.check(filter_ok,
                'В реестре контрагентов работает поиск по таблице',
                'поле «Поиск по таблице» с кнопками применения, очистки и '
                'сброса; фильтр по наименованию, ИНН, КПП и заметкам',
                'найдена только «Альфа-Тест»' if filter_ok
                else 'фильтр не работает')
    steps.check('>КПП</th>' not in contractors_html
                and 'name="date_range"' in contractors_html
                and 'title="Дата создания: с — по"' in contractors_html,
                'В реестре контрагентов нет столбца КПП и есть фильтр по дате',
                'столбец КПП убран, добавлено единое поле диапазона '
                '«Дата создания: с — по»',
                'столбец убран, фильтр по дате присутствует'
                if 'name="date_range"' in contractors_html
                else 'фильтр по дате отсутствует')
    statuses_ok = ('sort=status' in contractors_html
                   and '<span class="badge text-bg-success">активный</span>'
                   in contractors_html
                   and '<span class="badge text-bg-secondary">архивный</span>'
                   in contractors_html)
    steps.check(statuses_ok,
                'В реестре контрагентов выводится статус из DeletionMark',
                'столбец «Статус»: «активный» — зелёный бейдж, '
                '«архивный» — серый',
                'статусы отображаются бейджами' if statuses_ok
                else 'столбец «Статус» или бейджи отсутствуют')
    sort_asc = web.get('/contractors', query_string={
        'sort': 'name', 'dir': 'asc'}).get_data(as_text=True)
    sort_desc = web.get('/contractors', query_string={
        'sort': 'name', 'dir': 'desc'}).get_data(as_text=True)
    sorting_ok = ('▲' in sort_asc and '▼' in sort_desc
                  and 'name="sort" value="name"' in sort_asc
                  and 'name="dir" value="asc"' in sort_asc
                  and sort_asc.find('Альфа-Тест') < sort_asc.find('Бета-Тест')
                  and sort_desc.find('Бета-Тест') < sort_desc.find('Альфа-Тест'))
    steps.check(sorting_ok,
                'В реестре контрагентов работает сортировка по столбцам',
                'клик по заголовку сортирует по возрастанию (▲), повторный — '
                'по убыванию (▼); выбранная сортировка сохраняется в фильтре',
                'сортировка по наименованию работает' if sorting_ok
                else 'сортировка по столбцам не работает')

    # --- Шаг 6. Карточка контрагента ----------------------------------
    with app.app_context():
        contractor_id = Contractor.query.filter_by(inn='7701111111').first().id
    contractor_html = web.get(f'/contractors/{contractor_id}').get_data(as_text=True)
    requisites = ('Ключ 1С', 'Наименование', 'ИНН', 'КПП', 'Статус', 'Заметки')
    positions = [contractor_html.find(f'>{label}<') for label in requisites]
    steps.check(
        all(value in contractor_html for value in (
            'ООО «Альфа-Тест»', '7701111111', '770101001',
            ALPHA_CONTRACTOR_KEY))
        and all(pos >= 0 for pos in positions)
        and positions == sorted(positions),
        'Карточка контрагента содержит все реквизиты',
        'Ключ 1С, наименование, ИНН, КПП, статус и заметки — в заданном порядке',
        'реквизиты отображаются в нужном порядке'
        if positions == sorted(positions) else f'порядок нарушен: {positions}')
    tabs_ok = all(f'data-bs-target="#tab-{tab}"' in contractor_html
                  for tab in ('requisites', 'contracts', 'docs'))
    steps.check(tabs_ok and '<p class="text-muted mb-0">' not in contractor_html,
                'Разделы карточки контрагента оформлены вкладками',
                'вкладки «Данные», «Договоры», «Документы»; строки под '
                'заголовком нет',
                'вкладки и заголовок оформлены корректно'
                if tabs_ok else 'вкладки отсутствуют')
    steps.check(f'href="/contractors/{contractor_id}"' in contractors_html,
                'Из списка контрагентов открывается карточка',
                'наименование в списке — ссылка на карточку контрагента',
                'ссылка на карточку есть' if f'href="/contractors/{contractor_id}"'
                in contractors_html else 'ссылка на карточку отсутствует')
    actions_ok = ('<th class="text-end"></th>' in contractors_html
                  and f'/contractors/{contractor_id}/edit' in contractors_html
                  and 'fa-pencil' in contractors_html)
    steps.check(actions_ok,
                'В реестре контрагентов есть кнопка-карандаш в последнем столбце',
                'в конце таблицы — столбец с пустым заголовком и кнопкой '
                'перехода в карточку редактирования контрагента',
                'столбец и кнопка присутствуют' if actions_ok
                else 'столбец с карандашом отсутствует')

    # --- Шаг 6.2. Карточка редактирования контрагента ------------------
    edit_html = web.get(f'/contractors/{contractor_id}/edit').get_data(as_text=True)
    edit_form_ok = ('Просмотр' in edit_html
                    and 'name="notes"' in edit_html
                    and 'Редактируемые поля' in edit_html
                    and '<span class="badge text-bg-success">активный</span>'
                    in edit_html)
    steps.check(edit_form_ok,
                'Карточка редактирования контрагента содержит поле «Заметки»',
                'в заголовке — «Просмотр», в данных — статус, '
                'в редактируемых полях — только «Заметки»',
                'карточка редактирования оформлена корректно'
                if edit_form_ok else 'поле «Заметки» или статус отсутствуют')
    web.post(f'/contractors/{contractor_id}/edit',
             data={'notes': 'Проверка заметок контрагента'},
             follow_redirects=True)
    with app.app_context():
        saved_notes = db.session.get(Contractor, contractor_id).notes
    saved_html = web.get(f'/contractors/{contractor_id}').get_data(as_text=True)
    steps.check(saved_notes == 'Проверка заметок контрагента'
                and 'Проверка заметок контрагента' in saved_html,
                'Заметки контрагента сохраняются из карточки редактирования',
                'после сохранения заметки видны в карточке контрагента',
                f'в базе: «{saved_notes}»')

    # --- Шаг 6.1. Пагинация реестра контрагентов -----------------------
    with app.app_context():
        for i in range(1, 24):
            db.session.add(Contractor(
                external_ref=f'ffffffff-0000-0000-0000-{i:012d}',
                full_name=f'ООО «Пагинация-{i:02d}»',
                inn=f'7799{i:08d}', kpp=f'7799{i:05d}',
                notes='Демо-контрагент для проверки пагинации'))
        db.session.commit()
        contractors_count = Contractor.query.count()

    def _body_rows(html):
        return html.split('<tbody>', 1)[1].split('</tbody>', 1)[0].count('<tr>')

    page1 = web.get('/contractors').get_data(as_text=True)
    page2 = web.get('/contractors',
                    query_string={'page': 2}).get_data(as_text=True)
    rows1, rows2 = _body_rows(page1), _body_rows(page2)
    steps.check(contractors_count == 25 and rows1 == 20 and rows2 == 5
                and 'page=2' in page1,
                'В реестре контрагентов работает пагинация по 20 записей',
                '25 контрагентов: 20 на первой странице и 5 на второй',
                f'всего {contractors_count}, на странице 1 — {rows1}, '
                f'на странице 2 — {rows2}')

    # --- Шаг 7. Нередактируемые поля в карточке клиента ----------------
    edit_html = web.get(f'/clients/{alpha.id}/edit').get_data(as_text=True)
    read_only_ok = all(value in edit_html for value in (
        alpha.name, alpha.inn, alpha.kpp or '—', ALPHA_KEY,
        'Данные', 'Редактируемые поля'))
    steps.check(
        read_only_ok,
        'В карточке редактирования показаны нередактируемые поля',
        'наименование, ИНН, КПП, Ref_Key и статус доступны только для чтения',
        'информационные поля отображаются'
        if read_only_ok else 'информационные поля отсутствуют')
    header_ok = ('Просмотр' in edit_html
                 and f'href="/clients/{alpha.id}"' in edit_html)
    steps.check(header_ok,
                'В заголовке редактирования клиента есть кнопка «Просмотр»',
                'кнопка «Просмотр» ведёт в карточку клиента',
                'кнопка заголовка присутствует' if header_ok
                else 'кнопка заголовка отсутствует')
    steps.check('badge text-bg-info' not in html,
                'На странице списка клиентов нет badge «1С»',
                'бейдж источника удалён из реестра клиентов',
                'badge отсутствует' if 'badge text-bg-info' not in html
                else 'badge всё ещё отображается')

    # --- Шаг 8. Карточка клиента ---------------------------------------
    card_html = web.get(f'/clients/{alpha.id}').get_data(as_text=True)
    labels = ('Ключ 1С', 'Наименование', 'ИНН', 'КПП', 'Статус',
              'Дата создания', 'Дата обновления', 'Ответственный', 'Заметки',
              'URL OData (1С:Бухгалтерия)', 'Пользователь', 'Пароль')
    positions = [card_html.find(f'>{label}<') for label in labels]
    order_ok = (all(pos >= 0 for pos in positions)
                and positions == sorted(positions))
    steps.check(order_ok,
                'В карточке клиента реквизиты идут в заданном порядке',
                'Ключ 1С, наименование, ИНН, КПП, статус, дата создания, '
                'дата обновления, ответственный, заметки, URL OData, '
                'пользователь, пароль',
                'порядок реквизитов соблюдён' if order_ok
                else f'порядок нарушен: {positions}')
    header_ok = ('>1С</span>' not in card_html
                 and 'ответственный:' not in card_html
                 and 'badge text-bg-info' in card_html)
    steps.check(header_ok,
                'В заголовке карточки нет badge «1С» и подписи ответственного',
                'статус и ответственный отображаются в заголовке без подписи',
                'заголовок карточки оформлен корректно'
                if header_ok else 'заголовок карточки оформлен некорректно')

    # --- Шаг 8.1. При архивации клиента открытые договоры закрываются ---
    with app.app_context():
        alpha = Client.query.filter_by(inn='7701111111').first()
        alpha_id = alpha.id
        db.session.add_all([
            Contract(number='АРХ-АКТ', client_id=alpha_id,
                     signed_date=date.today(), status='active'),
            Contract(number='АРХ-ПРО', client_id=alpha_id,
                     signed_date=date.today(), status='draft'),
            Contract(number='АРХ-ЗАВ', client_id=alpha_id,
                     signed_date=date.today(), status='closed'),
        ])
        db.session.commit()
        # Повторная синхронизация, в которой «Альфа-Тест» помечена
        # на удаление в 1С (DeletionMark = 1).
        archived_organizations = [
            {**row, 'DeletionMark': True}
            if row['Ref_Key'] == ALPHA_KEY else row
            for row in ORGANIZATIONS
        ]
    with app.app_context():
        with fake_1c(organizations=archived_organizations,
                     contractors=CONTRACTORS):
            sync_clients()
        alpha_status = db.session.get(Client, alpha_id).status
        statuses = {c.number: c.status for c in
                    Contract.query.filter_by(client_id=alpha_id).all()}
        closed_count = sum(1 for value in statuses.values()
                           if value == 'closed')
    steps.check(
        alpha_status == 'archived' and len(statuses) == 3
        and closed_count == 3,
        'При архивации клиента его проекты и действующие договоры закрываются',
        'DeletionMark = 1 переводит клиента в архив, а его открытые '
        'договоры — в «завершённые»',
        f'статус клиента: {alpha_status}, договоры: {statuses}')

    # --- Шаг 9. Повторный запуск не создаёт дублей --------------------
    with app.app_context():
        contractors_before = Contractor.query.count()
        with fake_1c(organizations=ORGANIZATIONS, contractors=CONTRACTORS):
            stats = sync_clients()
        total_after = Client.query.count()
        contractors_after = Contractor.query.count()
    steps.check(stats['created'] == 0 and stats['contractors_created'] == 0
                and total_after == total
                and contractors_after == contractors_before,
                'Повторный запуск не дублирует записи',
                'новых клиентов и контрагентов 0, количество записей не изменилось',
                f"создано клиентов {stats['created']}, "
                f"контрагентов {stats['contractors_created']}; "
                f'в реестре {total_after} клиентов, '
                f'{contractors_after} контрагентов')

    # --- Шаг 10. Сортировка не сбрасывает страницу пагинации ----------
    with app.app_context():
        for i in range(1, 25):
            db.session.add(Client(name=f'ООО «Сортировка-{i:02d}»',
                                  inn=f'7788{i:08d}', status='active'))
        db.session.commit()
    page2_html = web.get('/clients', query_string={'page': 2}).get_data(as_text=True)
    sort_hrefs = re.findall(r'href="([^"]*sort=name[^"]*)"', page2_html)
    kept = bool(sort_hrefs) and all('page=2' in href for href in sort_hrefs)
    steps.check(kept,
                'Сортировка в реестре клиентов не сбрасывает страницу',
                'ссылки сортировки на второй странице сохраняют параметр page=2',
                (f'ссылок сортировки: {len(sort_hrefs)}, '
                 f'с page=2: {sum("page=2" in href for href in sort_hrefs)}')
                if sort_hrefs else 'ссылки сортировки не найдены')

    # --- Шаг 11. Пароли 1С сохраняются зашифрованными -----------------
    web.post('/bases', data={
        'odata_url': 'http://test-1c.local/odata/standard.odata/',
        'username': 'odata',
        'password': 'new-encrypted-secret',
    }, follow_redirects=True)
    web.post(f'/clients/{alpha_id}/edit', data={
        'responsible_id': '0',
        'notes': '',
        'odata_url': 'http://client-1c.local/odata/standard.odata/',
        'odata_username': 'client-odata',
        'odata_password': 'client-encrypted-secret',
    }, follow_redirects=True)
    with app.app_context():
        stored_setting = OneCSetting.get().password
        stored_client = db.session.get(Client, alpha_id).odata_password
        encrypted = (is_encrypted(stored_setting)
                     and decrypt_secret(stored_setting) == 'new-encrypted-secret'
                     and is_encrypted(stored_client)
                     and decrypt_secret(stored_client) == 'client-encrypted-secret')
    steps.check(encrypted,
                'Пароли подключений к 1С шифруются при сохранении',
                'в БД лежат шифртексты с префиксом enc:v1:, при чтении '
                'возвращаются исходные значения; старый открытый пароль '
                'из шага 1 синхронизация прочитала успешно',
                'оба пароля зашифрованы и расшифровываются'
                if encrypted else 'шифрование не применено')

    conclusion = ('Синхронизация клиентов и контрагентов выполнена, '
                  'дублирование отсутствует, пароли 1С зашифрованы.'
                  if steps.passed
                  else 'Синхронизация выполнена некорректно — см. шаги.')
    return steps, conclusion
