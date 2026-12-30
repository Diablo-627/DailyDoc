import asyncio
import hashlib
import hmac
import logging
import os
import shutil
import time
import zipfile
import tempfile
import re
from PIL import Image
from dotenv import load_dotenv
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from asyncio import Semaphore

# Импорты aiogram
from aiogram import Bot, Dispatcher, Router, F
from aiogram.enums import ParseMode, ContentType
from aiogram.types import (
    Message,
    FSInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup
)
from aiogram.filters import Command, StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage

# Для веб-сервера
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# Загрузка переменных окружения
load_dotenv()

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("bot.log"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Конфигурация
API_TOKEN = os.getenv("API_TOKEN")
if not API_TOKEN:
    raise ValueError("API_TOKEN environment variable is not set")

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
PHOTOS_DIR = os.path.join(BASE_DIR, "photos")
TEMP_DIR = os.path.join(BASE_DIR, "temp")
TEMPLATE_DOCX = os.path.join(BASE_DIR, "template22.docx")

# Вебхук
WEBHOOK_PATH = "/webhook"
# Telegram присылает этот секрет в заголовке каждого запроса. Он вычисляется из токена,
# поэтому отдельная переменная окружения не нужна, а посторонние его не знают.
WEBHOOK_SECRET = hashlib.sha256(f"webhook:{API_TOKEN}".encode()).hexdigest()

def get_webhook_url():
    """Адрес вебхука: WEBHOOK_URL, если задан, иначе адрес сервиса на Render"""
    url = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if url and not url.endswith(WEBHOOK_PATH):
        url += WEBHOOK_PATH
    return url

# Создание директорий
os.makedirs(PHOTOS_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)

# Ограничители параллелизма
executor = ThreadPoolExecutor(max_workers=3)
processing_semaphore = Semaphore(3)

# Инициализация бота
bot = Bot(token=API_TOKEN, parse_mode=ParseMode.HTML)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

# Константы
PHOTO_SIZES = {
    "ТБ1": (10.4,7.4),
    "ТБ2": (10.4,7.4),
    "ПРОЦЕСС1": (10.4,7.4),
    "ПРОЦЕСС2": (10.4,7.4),
    "ПРОЦЕСС3": (10.4,7.4),
    "ПРОЦЕСС4": (10.4,7.4),
    "ОБЩЕЕФОТО": (20.0, 12.0),
    "default": (10.4,7.4)
}

MAX_PHOTOS = 15  # Максимальное количество фото
photo_tags = [
    "ТБ1", "ТБ2",
    "ДО1", "ДО2", "ДО3", "ДО4",
    "ПОСЛЕ1", "ПОСЛЕ2", "ПОСЛЕ3", "ПОСЛЕ4",
    "ПРОЦЕСС1", "ПРОЦЕСС2", "ПРОЦЕСС3", "ПРОЦЕСС4",
    "ОБЩЕЕФОТО"
]

# Таймаут сессии (6 минут)
SESSION_TIMEOUT = 360

# Состояния
class ReportState(StatesGroup):
    fio = State()
    team = State()
    date = State()
    address = State()
    bags = State()
    fighters = State()
    input_photos = State()
    choosing_tag = State()

# Текстовый ответ на вопрос (не команда)
TEXT_ANSWER = F.text & ~F.text.startswith("/")

# Глобальные переменные
user_sessions = {}
session_lock = Lock()
session_timers = {}

def get_or_create_session(chat_id):
    """Потокобезопасное создание/получение сессии"""
    with session_lock:
        if chat_id not in user_sessions:
            user_sessions[chat_id] = {
                "fields": {
                    "{}1{}": "", "{}2{}": "", 
                    "{3}": "", "{4}": "", 
                    "{5}": "", "{6}": ""
                },
                "photos": {},
                "remaining_tags": photo_tags.copy(),
                "photo_queue": [],
                "current_file_id": None,
                "lock": Lock(),
                "processing": False
            }
        return user_sessions[chat_id]

async def reset_session_timer(chat_id, state):
    """Сброс и перезапуск таймера сессии"""
    # Отменяем существующий таймер
    if chat_id in session_timers:
        try:
            session_timers[chat_id].cancel()
        except:
            pass
    
    # Создаем новый таймер
    session_timers[chat_id] = asyncio.create_task(
        session_timeout_handler(chat_id, state)
    )

async def session_timeout_handler(chat_id, state):
    """Обработчик таймаута сессии"""
    await asyncio.sleep(SESSION_TIMEOUT)
    
    # Проверяем, существует ли еще сессия
    if chat_id not in user_sessions:
        return
    
    # Очищаем сессию
    with session_lock:
        if chat_id in user_sessions:
            # Удаляем временные файлы
            session = user_sessions[chat_id]
            for tag, path in session["photos"].items():
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except Exception as e:
                    logger.error(f"Ошибка удаления фото: {e}")
            
            # Удаляем сессию
            del user_sessions[chat_id]
    
    # Очищаем состояние
    await state.clear()
    
    # Отправляем уведомление пользователю
    try:
        await bot.send_message(
            chat_id,
            "⏳ Ваша сессия завершена из-за неактивности.\n"
            "Используйте /start чтобы начать заново."
        )
    except Exception as e:
        logger.error(f"Ошибка отправки сообщения о таймауте: {e}")

def resize_and_crop_image(image_path, target_width_cm, target_height_cm):
    """Агрессивное заполнение изображения до заданного размера без рамки"""
    # Константа
    CM_TO_PX = 37.8  # 1 cm ≈ 37.8 пикселей

    # Размеры в пикселях
    target_width_px = int(target_width_cm * CM_TO_PX)
    target_height_px = int(target_height_cm * CM_TO_PX)

    with Image.open(image_path) as img:
        if img.mode != 'RGB':
            img = img.convert('RGB')

        # Масштабируем с сохранением заполнения (cover)
        width, height = img.size
        target_ratio = target_width_px / target_height_px

        # Масштаб: выбираем большее, чтобы покрыть всё
        scale = max(
            target_width_px / width,
            target_height_px / height
        )
        scaled_width = int(width * scale)
        scaled_height = int(height * scale)

        img = img.resize((scaled_width, scaled_height), Image.LANCZOS)

        # Центрируем и кадрируем
        left = (scaled_width - target_width_px) // 2
        top = (scaled_height - target_height_px) // 2
        img = img.crop((
            left,
            top,
            left + target_width_px,
            top + target_height_px
        ))

        img.save(image_path, format="JPEG", quality=95, subsampling=0)
        logger.info(
            f"Агрессивное заполнение: {target_width_px}x{target_height_px}px без рамки"
        )
        
async def download_photo_with_retry(file_id: str, destination_path: str, max_attempts: int = 3) -> bool:
    """Загрузка фото с повторами"""
    for attempt in range(max_attempts):
        try:
            file = await bot.get_file(file_id)
            await bot.download_file(file.file_path, destination_path)
            
            start_time = time.time()
            while not os.path.exists(destination_path):
                if time.time() - start_time > 30:
                    logger.error("Таймаут загрузки файла")
                    return False
                await asyncio.sleep(1)
            
            return True
            
        except Exception as e:
            logger.error(f"Ошибка загрузки (попытка {attempt + 1}): {e}")
            if attempt < max_attempts - 1:
                await asyncio.sleep(3)
    
    return False

# Обработчики команд
@router.message(Command("start"))
async def start_command(message: Message, state: FSMContext):
    """Обработчик команды /start"""
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    with session["lock"]:
        session["fields"] = {k: "" for k in session["fields"]}
        session["photos"] = {}
        session["remaining_tags"] = photo_tags.copy()
        session["photo_queue"] = []
        session["current_file_id"] = None
        session["processing"] = False
    
    await reset_session_timer(chat_id, state)
    await state.set_state(ReportState.fio)
    await message.answer("Введите ФИО координатора:")

@router.message(Command("reset"))
async def reset_session(message: Message, state: FSMContext):
    """Сброс сессии"""
    chat_id = message.chat.id
    with session_lock:
        if chat_id in user_sessions:
            for tag, path in user_sessions[chat_id]["photos"].items():
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except Exception as e:
                    logger.error(f"Ошибка удаления фото: {e}")
            del user_sessions[chat_id]
    
    # Отменяем таймер
    if chat_id in session_timers:
        try:
            session_timers[chat_id].cancel()
            del session_timers[chat_id]
        except:
            pass
    
    await state.clear()
    await message.answer("Сессия сброшена. Введите /start для начала.")

@router.message(Command("help"))
async def help_handler(message: Message):
    """Обработчик команды /help"""
    help_text = (
        "Доступные команды:\n"
        "/start - Начать заполнение отчета\n"
        "/reset - Сбросить текущую сессию\n"
        "/generate - Сгенерировать отчет (если все фото собраны)\n"
        "/help - Показать эту справку"
    )
    await message.answer(help_text)

@router.message(Command("generate"))
async def generate_command(message: Message, state: FSMContext):
    """Команда для принудительной генерации отчета"""
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    # Проверяем, есть ли необходимые данные
    if not session["fields"]["{}1{}"]:
        await message.answer("Сначала заполните основные данные. Введите /start")
        return
    
    # Очищаем очередь фото
    with session["lock"]:
        session["photo_queue"] = []
        session["current_file_id"] = None
        session["processing"] = False
    
    # Генерируем отчет
    await generate_docx(message, chat_id, state)

# Обработчики состояний
@router.message(ReportState.fio, TEXT_ANSWER)
async def handle_fio(message: Message, state: FSMContext):
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    with session["lock"]:
        session["fields"]["{}1{}"] = message.text
    
    await reset_session_timer(chat_id, state)
    await state.set_state(ReportState.team)
    await message.answer("Введите название отряда:")

@router.message(ReportState.team, TEXT_ANSWER)
async def handle_team(message: Message, state: FSMContext):
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    with session["lock"]:
        session["fields"]["{}2{}"] = message.text
    
    await reset_session_timer(chat_id, state)
    await state.set_state(ReportState.date)
    await message.answer("Введите дату уборки:")

@router.message(ReportState.date, TEXT_ANSWER)
async def handle_date(message: Message, state: FSMContext):
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    with session["lock"]:
        session["fields"]["{3}"] = message.text
    
    await reset_session_timer(chat_id, state)
    await state.set_state(ReportState.address)
    await message.answer("Введите адрес уборки:")

@router.message(ReportState.address, TEXT_ANSWER)
async def handle_address(message: Message, state: FSMContext):
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    with session["lock"]:
        session["fields"]["{4}"] = message.text
    
    await reset_session_timer(chat_id, state)
    await state.set_state(ReportState.bags)
    await message.answer("Введите количество мешков:")

@router.message(ReportState.bags, TEXT_ANSWER)
async def handle_bags(message: Message, state: FSMContext):
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    with session["lock"]:
        session["fields"]["{5}"] = message.text
    
    await reset_session_timer(chat_id, state)
    await state.set_state(ReportState.fighters)
    await message.answer("Введите количество бойцов:")

@router.message(ReportState.fighters, TEXT_ANSWER)
async def handle_fighters(message: Message, state: FSMContext):
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    with session["lock"]:
        session["fields"]["{6}"] = message.text
    
    await reset_session_timer(chat_id, state)
    await state.set_state(ReportState.input_photos)
    await message.answer("Отправляйте фото. Для каждого будет запрошен тип.")

@router.message(
    StateFilter(
        ReportState.fio, ReportState.team, ReportState.date,
        ReportState.address, ReportState.bags, ReportState.fighters
    ),
    ~F.text
)
async def handle_not_text(message: Message, state: FSMContext):
    """Фото, стикер и т.п. вместо текстового ответа"""
    await reset_session_timer(message.chat.id, state)
    await message.answer("Сейчас нужен ответ текстом. Фото можно будет отправить после заполнения всех полей.")

# Обработчики фото
@router.message(StateFilter(ReportState.input_photos, ReportState.choosing_tag), F.photo)
async def handle_photo_only(message: Message, state: FSMContext):
    """Обработчик фото (игнорирует подписи)"""
    chat_id = message.chat.id
    session = get_or_create_session(chat_id)
    
    await reset_session_timer(chat_id, state)
    
    # Внутри блокировки нельзя вызывать await: она остановит весь бот
    warning = None
    with session["lock"]:
        # Проверяем, не превышен ли лимит фото
        if len(session["photos"]) >= MAX_PHOTOS:
            warning = f"⚠️ Достигнут лимит в {MAX_PHOTOS} фото! Используйте /generate для создания отчета"
        # Проверяем, есть ли еще доступные теги
        elif not session["remaining_tags"]:
            warning = "⚠️ Все типы фото использованы! Используйте /generate для создания отчета"
        else:
            session["photo_queue"].append(message.photo[-1].file_id)
            logger.info(f"Фото добавлено в очередь. Всего в очереди: {len(session['photo_queue'])}")
    
    if warning:
        await message.answer(warning)
        return
    
    # Если это первое фото в очереди - начинаем обработку
    if len(session["photo_queue"]) == 1:
        await process_next_photo(chat_id, state)

@router.message(F.photo)
async def handle_photo_without_report(message: Message):
    """Фото, когда отчет не начат (например, бот перезапустился)"""
    await message.answer("Отчет не начат. Введите /start и заполните данные, затем отправьте фото.")

async def process_next_photo(chat_id: int, state: FSMContext):
    """Обработка следующего фото в очереди"""
    session = get_or_create_session(chat_id)
    
    # Внутри блокировки нельзя вызывать await: она остановит весь бот
    warning = None
    with session["lock"]:
        if session["processing"] or not session["photo_queue"]:
            return
            
        # Проверяем, не превышен ли лимит фото
        if len(session["photos"]) >= MAX_PHOTOS:
            session["photo_queue"] = []
            warning = f"⚠️ Достигнут лимит в {MAX_PHOTOS} фото! Используйте /generate"
        elif not session["remaining_tags"]:
            session["photo_queue"] = []
            warning = "⚠️ Все типы фото использованы! Используйте /generate"
        else:
            session["current_file_id"] = session["photo_queue"][0]  # Берем первое фото, но не удаляем из очереди
            session["processing"] = True
    
    if warning:
        await bot.send_message(chat_id, warning)
        return
    
    # Показываем фото с кнопками выбора типа
    buttons = [
        [InlineKeyboardButton(text=tag, callback_data=f"tag_{tag}")] 
        for tag in session["remaining_tags"]
    ]
    
    # Добавляем кнопку "Пропустить"
    buttons.append([InlineKeyboardButton(text="⏭ Пропустить", callback_data="tag_skip")])
    
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    
    try:
        await bot.send_photo(
            chat_id=chat_id,
            photo=session["current_file_id"],
            caption="Выберите тип этого фото или пропустите:",
            reply_markup=markup
        )
        await state.set_state(ReportState.choosing_tag)
    except Exception as e:
        logger.error(f"Ошибка отправки фото: {e}")
        with session["lock"]:
            # Удаляем текущее фото из очереди (которое не удалось отправить)
            if session["photo_queue"]:
                session["photo_queue"].pop(0)
            session["current_file_id"] = None
            session["processing"] = False

@router.callback_query(F.data.startswith("tag_"))
async def handle_photo_tag(callback: CallbackQuery, state: FSMContext):
    """Обработчик выбора типа фото"""
    chat_id = callback.message.chat.id
    session = get_or_create_session(chat_id)
    tag = callback.data.replace("tag_", "")
    
    await reset_session_timer(chat_id, state)
    
    # Обработка пропуска фото
    if tag == "skip":
        try:
            await callback.message.delete()
        except:
            pass
        
        await callback.message.answer("⏭ Фото пропущено.")
        
        with session["lock"]:
            # Удаляем текущее фото из очереди
            if session["photo_queue"]:
                session["photo_queue"].pop(0)
            session["current_file_id"] = None
            session["processing"] = False
        
        # Обрабатываем следующее фото, если есть
        if session["photo_queue"]:
            await process_next_photo(chat_id, state)
        else:
            # Если фото больше нет, но остались теги, напоминаем о них
            if session["remaining_tags"]:
                await callback.message.answer(f"Остались невыбранные типы: {', '.join(session['remaining_tags'])}\nОтправьте фото или используйте /generate")
        return
    
    # Обычная обработка выбора тега
    if not session["current_file_id"]:
        await callback.answer("Фото уже обработано")
        return
    
    # Сохраняем фото
    photo_path = os.path.join(PHOTOS_DIR, f"{chat_id}_{tag}.jpg")
    if await download_photo_with_retry(session["current_file_id"], photo_path):
        width, height = PHOTO_SIZES.get(tag, PHOTO_SIZES["default"])
        
        async with processing_semaphore:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                executor,
                resize_and_crop_image,
                photo_path, width, height
            )
        
        # Удаляем сообщение с фото и кнопками
        try:
            await callback.message.delete()
        except Exception as e:
            logger.error(f"Ошибка при удалении сообщения: {e}")
        
        # Отправляем новое текстовое сообщение вместо редактирования
        await callback.message.answer(f"✅ Фото сохранено как: {tag}")
        
        with session["lock"]:
            # Удаляем обработанное фото из очереди
            if session["photo_queue"]:
                session["photo_queue"].pop(0)
            
            session["photos"][tag] = photo_path
            if tag in session["remaining_tags"]:
                session["remaining_tags"].remove(tag)
            session["current_file_id"] = None
            session["processing"] = False
        
        # Обрабатываем следующее фото, если есть
        if session["photo_queue"]:
            await process_next_photo(chat_id, state)
        elif not session["remaining_tags"] or len(session["photos"]) >= MAX_PHOTOS:
            await generate_docx(callback.message, chat_id, state)
    else:
        # Отправляем новое сообщение об ошибке
        await callback.message.answer("❌ Ошибка загрузки фото")
        with session["lock"]:
            # Удаляем текущее фото из очереди
            if session["photo_queue"]:
                session["photo_queue"].pop(0)
            session["current_file_id"] = None
            session["processing"] = False
        
        # Обрабатываем следующее фото, если есть
        if session["photo_queue"]:
            await process_next_photo(chat_id, state)

    # После готового отчета сессии уже нет, и возвращать состояние не нужно
    if chat_id in user_sessions:
        await state.set_state(ReportState.input_photos)

# Игнорирование текста (кроме команд)
@router.message(F.text)
async def ignore_text_messages(message: Message, state: FSMContext):
    """Игнорирует текст, если это не команда"""
    if not message.text.startswith('/'):
        return
    await reset_session_timer(message.chat.id, state)
    await message.answer("Используйте /help для списка команд")

# Генерация документа
async def replace_image_in_docx(doc_path: str, image_tag: str, new_image_path: str):
    """Замена изображения в docx"""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with zipfile.ZipFile(doc_path, 'r') as zip_ref:
            zip_ref.extractall(tmp_dir)
        
        document_xml_path = os.path.join(tmp_dir, 'word', 'document.xml')
        relationships_path = os.path.join(tmp_dir, 'word', '_rels', 'document.xml.rels')
        
        tree = ET.parse(document_xml_path)
        root = tree.getroot()
        
        namespaces = {
            'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
            'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
            'pic': 'http://schemas.openxmlformats.org/drawingml/2006/picture',
            'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing'
        }
        
        for prefix, uri in namespaces.items():
            ET.register_namespace(prefix, uri)
        
        found = False
        for pic in root.findall('.//pic:pic', namespaces):
            nv_pr = pic.find('pic:nvPicPr/pic:cNvPr', namespaces)
            if nv_pr is not None and nv_pr.get('descr') == image_tag:
                blip = pic.find('.//a:blip', namespaces)
                if blip is not None:
                    r_id = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                    
                    rel_tree = ET.parse(relationships_path)
                    rel_root = rel_tree.getroot()
                    
                    for rel in rel_root.findall('.//{http://schemas.openxmlformats.org/package/2006/relationships}Relationship'):
                        if rel.get('Id') == r_id:
                            image_file = os.path.join(tmp_dir, 'word', rel.get('Target'))
                            shutil.copy(new_image_path, image_file)
                            found = True
                            break
        
        if not found:
            logger.warning(f"Тег {image_tag} не найден")
        
        tree.write(document_xml_path, encoding='UTF-8', xml_declaration=True)
        
        with zipfile.ZipFile(doc_path, 'w') as zip_ref:
            for root, dirs, files in os.walk(tmp_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    arcname = os.path.relpath(file_path, tmp_dir)
                    zip_ref.write(file_path, arcname)


async def generate_docx(message: Message, chat_id: int, state: FSMContext):
    """Генерация итогового документа"""
    session = get_or_create_session(chat_id)
    user_temp_dir = os.path.join(TEMP_DIR, str(chat_id))
    os.makedirs(user_temp_dir, exist_ok=True)
    
    # Формируем имя файла на основе имени координатора
    coordinator_name = session["fields"]["{}1{}"]
    # Удаляем недопустимые символы для имени файла
    safe_name = re.sub(r'[\\/*?:"<>|]', "", coordinator_name)[:50]  # Ограничиваем длину
    output_path = os.path.join(user_temp_dir, f"{safe_name}_отчёт.docx")
    
    try:
        shutil.copy(TEMPLATE_DOCX, output_path)
        
        # Проверка фото
        missing_photos = [tag for tag, path in session["photos"].items() 
                         if not os.path.exists(path)]
        if missing_photos:
            await message.answer(f"Отсутствуют фото: {', '.join(missing_photos)}")
            return
        
        # Замена изображений
        for tag, image_path in session["photos"].items():
            await replace_image_in_docx(output_path, tag, image_path)
        
        # Замена текста
        with tempfile.TemporaryDirectory() as tmp_dir:
            with zipfile.ZipFile(output_path, 'r') as zip_ref:
                zip_ref.extractall(tmp_dir)
            
            document_xml_path = os.path.join(tmp_dir, 'word', 'document.xml')
            tree = ET.parse(document_xml_path)
            root = tree.getroot()
            
            namespaces = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
            ET.register_namespace('w', namespaces['w'])
            
            for text_elem in root.findall('.//w:t', namespaces):
                if text_elem.text:
                    for key, val in session["fields"].items():
                        if key in text_elem.text:
                            text_elem.text = text_elem.text.replace(key, val)
            
            tree.write(document_xml_path, encoding='UTF-8', xml_declaration=True)
            
            with zipfile.ZipFile(output_path, 'w') as zip_ref:
                for root, dirs, files in os.walk(tmp_dir):
                    for file in files:
                        file_path = os.path.join(root, file)
                        arcname = os.path.relpath(file_path, tmp_dir)
                        zip_ref.write(file_path, arcname)
        
        if not os.path.exists(output_path):
            await message.answer("Ошибка создания отчета")
            return
        
        await bot.send_document(chat_id, FSInputFile(output_path), caption="Ваш отчет")
        
        # Очищаем сессию после успешной генерации
        with session_lock:
            if chat_id in user_sessions:
                # Удаляем временные фото
                for tag, path in user_sessions[chat_id]["photos"].items():
                    try:
                        if os.path.exists(path):
                            os.remove(path)
                    except Exception as e:
                        logger.error(f"Ошибка удаления фото: {e}")
                # Удаляем сессию
                del user_sessions[chat_id]
        
        # Отменяем таймер
        if chat_id in session_timers:
            try:
                session_timers[chat_id].cancel()
                del session_timers[chat_id]
            except:
                pass
        
        # Очищаем состояние
        await state.clear()
        
    except Exception as e:
        logger.error(f"Ошибка генерации: {e}", exc_info=True)
        await message.answer("Ошибка генерации отчета")
    finally:
        # Очистка временных файлов
        try:
            shutil.rmtree(user_temp_dir)
        except Exception as e:
            logger.error(f"Ошибка очистки временных файлов: {e}")

# Запуск/остановка
async def on_startup(dispatcher: Dispatcher):
    """Действия при запуске"""
    logger.info("Бот запущен")
    webhook_url = get_webhook_url()
    if not webhook_url:
        logger.warning("Адрес вебхука не задан: укажите WEBHOOK_URL")
        return
    
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            await bot.set_webhook(webhook_url, secret_token=WEBHOOK_SECRET)
            logger.info(f"Вебхук установлен: {webhook_url}")
            return
        except Exception as e:
            logger.error(f"Ошибка установки вебхука (попытка {attempt}): {e}")
            if attempt == max_attempts:
                raise
            await asyncio.sleep(3)

async def on_shutdown(dispatcher: Dispatcher):
    """Действия при остановке"""
    # Вебхук здесь не удаляем: при деплое Render останавливает старую копию уже после
    # запуска новой, а уснувший бот просыпается именно от запроса на вебхук.
    logger.info("Бот останавливается")
    
    # Очистка временных файлов (только рабочие папки, шаблоны не трогаем)
    for work_dir in (PHOTOS_DIR, TEMP_DIR):
        for root, dirs, files in os.walk(work_dir):
            for file in files:
                if file.endswith((".jpg", ".docx")):
                    try:
                        os.remove(os.path.join(root, file))
                    except Exception as e:
                        logger.error(f"Ошибка очистки: {e}")
    
    # Очистка сессий
    with session_lock:
        user_sessions.clear()
    
    # Отменяем все таймеры
    for timer in session_timers.values():
        try:
            timer.cancel()
        except:
            pass
    session_timers.clear()

@web.middleware
async def check_webhook_secret(request: web.Request, handler):
    """Пропускает на вебхук только запросы от Telegram"""
    if request.path == WEBHOOK_PATH:
        received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(received.encode(errors="replace"), WEBHOOK_SECRET.encode()):
            return web.Response(status=401, text="Unauthorized")
    return await handler(request)

async def healthz(request: web.Request):
    """Проверка работоспособности для Render"""
    return web.Response(text="ok")

def create_app() -> web.Application:
    app = web.Application(middlewares=[check_webhook_secret])
    app.router.add_get("/healthz", healthz)
    
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)
    return app

# Запуск приложения
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    web.run_app(create_app(), host="0.0.0.0", port=port)
