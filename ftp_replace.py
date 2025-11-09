#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Скрипт для автоматической замены IP-адресов в файлах на удалённых FTP-серверах.
"""

import argparse
import json
import logging
import os
import re
import shutil
import sys
from datetime import datetime
from difflib import unified_diff
from ftplib import FTP, error_perm, error_temp, error_reply
from pathlib import Path
from typing import Dict, List, Optional, Tuple


class FTPReplacer:
    """Класс для работы с FTP-серверами и замены IP-адресов в файлах."""
    
    def __init__(self, config_file: str, log_file: str, dry_run: bool = False):
        """
        Инициализация FTP-реплейсера.
        
        Args:
            config_file: Путь к конфигурационному файлу
            log_file: Путь к файлу логов
            dry_run: Режим тестирования без изменений
        """
        self.config_file = config_file
        self.log_file = log_file
        self.dry_run = dry_run
        self.temp_dir = Path.cwd() / f"ftp_temp_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        self.stats = {
            'servers_processed': 0,
            'servers_skipped': 0,
            'files_found': 0,
            'files_downloaded': 0,
            'files_modified': 0,
            'files_uploaded': 0,
            'errors': 0
        }
        
        # Настройка логирования
        self._setup_logging()
        
        # Загрузка конфигурации
        self.config = self._load_config()
        
    def _setup_logging(self):
        """Настройка системы логирования."""
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s - %(levelname)s - %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S',
            handlers=[
                logging.FileHandler(self.log_file, encoding='utf-8'),
                logging.StreamHandler(sys.stdout)
            ]
        )
        self.logger = logging.getLogger(__name__)
        
    def _load_config(self) -> Dict:
        """Загрузка конфигурационного файла."""
        try:
            with open(self.config_file, 'r', encoding='utf-8') as f:
                config = json.load(f)
            self.logger.info(f"Конфигурация загружена из {self.config_file}")
            return config
        except FileNotFoundError:
            self.logger.error(f"Конфигурационный файл не найден: {self.config_file}")
            sys.exit(1)
        except json.JSONDecodeError as e:
            self.logger.error(f"Ошибка парсинга JSON: {e}")
            sys.exit(1)
    
    def _create_temp_dir(self):
        """Создание временной директории для скачанных файлов."""
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.logger.info(f"Создана временная директория: {self.temp_dir}")
    
    def _set_ftp_type(self, ftp: FTP, mode: str) -> bool:
        """
        Безопасная установка типа передачи FTP.
        
        Args:
            ftp: Объект FTP
            mode: 'A' для ASCII или 'I' для binary
            
        Returns:
            True если успешно, False если ошибка
        """
        try:
            resp = ftp.sendcmd(f'TYPE {mode}')
            # Некоторые серверы возвращают "200 TYPE is now ASCII" или "200 TYPE is now 8-bit binary"
            # Это нормальный ответ, не ошибка
            if '200' in resp or 'TYPE' in resp.upper():
                return True
            return False
        except error_reply as e:
            # Если ответ содержит "TYPE", это нормально
            if 'TYPE' in str(e).upper():
                return True
            return False
        except Exception:
            return False
    
    def _connect_ftp(self, server_config: Dict) -> Optional[FTP]:
        """
        Подключение к FTP-серверу.
        
        Args:
            server_config: Конфигурация сервера
            
        Returns:
            Объект FTP или None при ошибке
        """
        host = server_config.get('host')
        port = server_config.get('port', 21)
        username = server_config.get('username', 'anonymous')
        password = server_config.get('password', '')
        timeout = server_config.get('timeout', 30)
        
        try:
            self.logger.info(f"Подключение к {host}:{port}...")
            ftp = FTP()
            ftp.connect(host, port, timeout=timeout)
            ftp.login(username, password)
            # Устанавливаем бинарный режим передачи
            self._set_ftp_type(ftp, 'I')
            self.logger.info(f"Успешное подключение к {host}")
            return ftp
        except (error_perm, error_temp, OSError) as e:
            self.logger.error(f"Ошибка подключения к {host}: {e}")
            self.stats['errors'] += 1
            return None
    
    def _find_ip_in_file(self, content: str) -> Optional[str]:
        """
        Автоматическое определение первого IP-адреса в файле.
        
        Args:
            content: Содержимое файла
            
        Returns:
            Найденный IP-адрес или None
        """
        # Регулярное выражение для поиска IP-адресов
        ip_pattern = r'\b(?:\d{1,3}\.){3}\d{1,3}\b'
        matches = re.findall(ip_pattern, content)
        
        if matches:
            # Проверяем валидность IP-адресов
            for match in matches:
                parts = match.split('.')
                if all(0 <= int(part) <= 255 for part in parts):
                    return match
        return None
    
    def _replace_ip(self, content: str, old_ip: str, new_ip: str) -> Tuple[str, int]:
        """
        Замена IP-адреса в содержимом файла.
        
        Args:
            content: Исходное содержимое
            old_ip: Старый IP-адрес
            new_ip: Новый IP-адрес
            
        Returns:
            Кортеж (новое содержимое, количество замен)
        """
        # Используем word boundary для точного совпадения
        pattern = r'\b' + re.escape(old_ip) + r'\b'
        new_content, count = re.subn(pattern, new_ip, content)
        return new_content, count
    
    def _download_file(self, ftp: FTP, remote_path: str, local_path: Path) -> bool:
        """
        Скачивание файла с FTP-сервера.
        
        Args:
            ftp: Объект FTP
            remote_path: Путь на сервере
            local_path: Локальный путь
            
        Returns:
            True при успехе, False при ошибке
        """
        try:
            # Устанавливаем бинарный режим перед скачиванием
            self._set_ftp_type(ftp, 'I')
            
            # Создаём директории если нужно
            local_path.parent.mkdir(parents=True, exist_ok=True)
            
            with open(local_path, 'wb') as f:
                ftp.retrbinary(f'RETR {remote_path}', f.write)
            
            self.logger.info(f"Скачан файл: {remote_path} -> {local_path}")
            return True
        except error_reply as e:
            # Ошибка PASV режима - пробуем активный режим
            self.logger.warning(f"Ошибка PASV режима при скачивании {remote_path}: {e}")
            self.logger.info("Попытка использовать активный режим (PORT)...")
            try:
                # Устанавливаем активный режим
                ftp.set_pasv(False)
                # Устанавливаем бинарный режим снова
                self._set_ftp_type(ftp, 'I')
                
                with open(local_path, 'wb') as f:
                    ftp.retrbinary(f'RETR {remote_path}', f.write)
                
                self.logger.info(f"Скачан файл (активный режим): {remote_path} -> {local_path}")
                return True
            except Exception as e2:
                self.logger.error(f"Ошибка скачивания {remote_path} в активном режиме: {e2}")
                self.stats['errors'] += 1
                return False
        except (error_perm, error_temp, OSError) as e:
            self.logger.error(f"Ошибка скачивания {remote_path}: {e}")
            self.stats['errors'] += 1
            return False
        except Exception as e:
            self.logger.error(f"Неожиданная ошибка при скачивании {remote_path}: {e}")
            self.stats['errors'] += 1
            return False
    
    def _upload_file(self, ftp: FTP, local_path: Path, remote_path: str) -> bool:
        """
        Загрузка файла на FTP-сервер.
        
        Args:
            ftp: Объект FTP
            local_path: Локальный путь
            remote_path: Путь на сервере
            
        Returns:
            True при успехе, False при ошибке
        """
        try:
            # Устанавливаем бинарный режим перед загрузкой
            self._set_ftp_type(ftp, 'I')
            
            # Создаём директории на сервере если нужно
            remote_dir = os.path.dirname(remote_path)
            if remote_dir:
                self._ensure_remote_dir(ftp, remote_dir)
            
            with open(local_path, 'rb') as f:
                ftp.storbinary(f'STOR {remote_path}', f)
            
            self.logger.info(f"Загружен файл: {local_path} -> {remote_path}")
            return True
        except error_reply as e:
            # Ошибка PASV режима - пробуем активный режим
            self.logger.warning(f"Ошибка PASV режима при загрузке {remote_path}: {e}")
            self.logger.info("Попытка использовать активный режим (PORT)...")
            try:
                # Устанавливаем активный режим
                ftp.set_pasv(False)
                # Устанавливаем бинарный режим снова
                self._set_ftp_type(ftp, 'I')
                
                # Создаём директории на сервере если нужно (повторно)
                remote_dir = os.path.dirname(remote_path)
                if remote_dir:
                    self._ensure_remote_dir(ftp, remote_dir)
                
                with open(local_path, 'rb') as f:
                    ftp.storbinary(f'STOR {remote_path}', f)
                
                self.logger.info(f"Загружен файл (активный режим): {local_path} -> {remote_path}")
                return True
            except Exception as e2:
                self.logger.error(f"Ошибка загрузки {remote_path} в активном режиме: {e2}")
                self.stats['errors'] += 1
                return False
        except (error_perm, error_temp, OSError) as e:
            self.logger.error(f"Ошибка загрузки {remote_path}: {e}")
            self.stats['errors'] += 1
            return False
        except Exception as e:
            self.logger.error(f"Неожиданная ошибка при загрузке {remote_path}: {e}")
            self.stats['errors'] += 1
            return False
    
    def _ensure_remote_dir(self, ftp: FTP, remote_dir: str):
        """
        Создание директории на сервере если её нет.
        
        Args:
            ftp: Объект FTP
            remote_dir: Путь к директории
        """
        try:
            # Пытаемся перейти в директорию
            ftp.cwd(remote_dir)
        except error_perm:
            # Если не получилось, создаём директорию
            parent_dir = os.path.dirname(remote_dir.rstrip('/'))
            if parent_dir and parent_dir != remote_dir:
                self._ensure_remote_dir(ftp, parent_dir)
            try:
                ftp.mkd(remote_dir)
                self.logger.info(f"Создана директория на сервере: {remote_dir}")
            except error_perm:
                # Возможно директория уже существует
                pass
    
    def _get_full_remote_path(self, remote_path: str, base_dir: str = '') -> str:
        """
        Формирует полный путь на сервере из относительного пути и base_dir.
        
        Args:
            remote_path: Относительный путь к файлу
            base_dir: Базовая директория на сервере
            
        Returns:
            Полный путь на сервере
        """
        if base_dir:
            base_dir_clean = base_dir.rstrip('/')
            remote_path_clean = remote_path.lstrip('/')
            base_dir_name = base_dir_clean.lstrip('/')
            
            if remote_path_clean.startswith(base_dir_name):
                # Путь уже содержит base_dir
                full_path = '/' + remote_path_clean if not remote_path_clean.startswith('/') else remote_path_clean
            else:
                # Объединяем пути
                full_path = f"{base_dir_clean}/{remote_path_clean}".replace('//', '/')
        else:
            full_path = '/' + remote_path.lstrip('/') if remote_path else remote_path
        
        return full_path
    
    def _find_files(self, ftp: FTP, pattern: str, base_dir: str = '', exclude_dirs: List[str] = None) -> List[str]:
        """
        Рекурсивный поиск файлов на FTP-сервере по шаблону.
        
        Args:
            ftp: Объект FTP
            pattern: Шаблон имени файла (regex)
            base_dir: Базовая директория для поиска
            exclude_dirs: Список директорий для исключения из поиска
            
        Returns:
            Список путей к найденным файлам (относительно base_dir, без самого base_dir)
        """
        found_files = []
        regex = re.compile(pattern)
        exclude_dirs = exclude_dirs or []
        
        try:
            self.logger.info(f"Начинаем рекурсивный поиск файлов...")
            if exclude_dirs:
                self.logger.info(f"Исключаемые директории: {', '.join(exclude_dirs)}")
            
            # Переходим в базовую директорию
            if base_dir:
                try:
                    ftp.cwd(base_dir)
                    self.logger.info(f"Переход в базовую директорию: {base_dir}")
                except error_perm:
                    self.logger.warning(f"Не удалось перейти в директорию: {base_dir}")
                    return []
            
            # Начинаем поиск с пустой строки (мы уже в base_dir)
            self._find_files_recursive(ftp, regex, found_files, '', exclude_dirs)
            
            self.logger.info(f"Поиск завершён. Всего найдено файлов: {len(found_files)}")
            
        except Exception as e:
            self.logger.error(f"Ошибка при поиске файлов: {e}")
            self.stats['errors'] += 1
        
        return found_files
    
    def _parse_list_line(self, line: str) -> Optional[Tuple[str, bool]]:
        """
        Парсинг строки LIST команды FTP.
        
        Args:
            line: Строка из LIST
            
        Returns:
            Кортеж (имя, является_директорией) или None
        """
        if not line.strip():
            return None
        
        # Unix-подобный формат: drwxr-xr-x 2 user group size date time name
        # Windows формат: date time <DIR> name или date time size name
        # Простой формат: name
        
        line = line.strip()
        
        # Проверяем Unix-подобный формат
        if len(line) > 10 and line[0] in 'd-':
            is_dir = line[0] == 'd'
            parts = line.split()
            if len(parts) >= 9:
                name = ' '.join(parts[8:])
                return (name, is_dir)
        
        # Проверяем Windows формат
        parts = line.split()
        if len(parts) >= 4:
            # Ищем <DIR> маркер
            if '<DIR>' in parts:
                dir_index = parts.index('<DIR>')
                if dir_index + 1 < len(parts):
                    name = ' '.join(parts[dir_index + 1:])
                    return (name, True)
            # Иначе это файл (дата время размер имя)
            elif len(parts) >= 4:
                # Последняя часть - имя файла
                name = ' '.join(parts[3:])
                # Проверяем, что это не размер (число)
                try:
                    int(parts[2])
                    return (name, False)
                except ValueError:
                    pass
        
        # Если не удалось распарсить, считаем что это имя файла/директории
        return (line, False)
    
    def _is_excluded_dir(self, dir_name: str, dir_path: str, exclude_dirs: List[str]) -> bool:
        """
        Проверяет, должна ли директория быть исключена из поиска.
        
        Args:
            dir_name: Имя директории
            dir_path: Полный путь к директории (относительно base_dir)
            exclude_dirs: Список директорий для исключения
            
        Returns:
            True если директория должна быть исключена
        """
        if not exclude_dirs:
            return False
        
        # Нормализуем пути
        dir_path_normalized = dir_path.replace('\\', '/').lstrip('/')
        dir_name_normalized = dir_name.replace('\\', '/')
        
        for exclude_pattern in exclude_dirs:
            exclude_normalized = exclude_pattern.replace('\\', '/').lstrip('/')
            
            # Проверяем точное совпадение имени директории (без пути)
            if dir_name_normalized == exclude_normalized:
                return True
            
            # Проверяем точное совпадение пути
            if dir_path_normalized == exclude_normalized:
                return True
            
            # Проверяем, начинается ли путь с исключаемого паттерна + '/'
            # Это означает, что исключается поддиректория, а не родительская
            if dir_path_normalized.startswith(exclude_normalized + '/'):
                return True
            
            # Проверяем, является ли путь частью исключаемого паттерна
            # Например, если исключаем "wp-content/uploads", то "wp-content/uploads/2024" тоже исключается
            if exclude_normalized.startswith(dir_path_normalized + '/'):
                # Текущая директория является родительской для исключаемой - не исключаем
                continue
            
            # Проверяем, содержит ли путь исключаемый паттерн как отдельную часть пути
            # Например, если путь "some/path/wp-content/uploads", а исключаем "wp-content/uploads"
            if '/' + exclude_normalized + '/' in '/' + dir_path_normalized + '/' or \
               dir_path_normalized.endswith('/' + exclude_normalized):
                return True
        
        return False
    
    def _find_files_recursive(self, ftp: FTP, regex: re.Pattern, found_files: List[str], 
                             current_dir: str = '', exclude_dirs: List[str] = None):
        """
        Рекурсивный поиск файлов.
        
        Args:
            ftp: Объект FTP
            regex: Скомпилированное регулярное выражение
            found_files: Список для сохранения найденных файлов
            current_dir: Текущая директория
            exclude_dirs: Список директорий для исключения из поиска
        """
        exclude_dirs = exclude_dirs or []
        
        try:
            # Логируем текущую директорию
            if current_dir:
                self.logger.info(f"  📁 Поиск в директории: {current_dir}...")
            else:
                self.logger.info(f"  📁 Поиск в корневой директории...")
            
            items = []
            # Используем retrlines с обработкой ошибок кодировки
            try:
                # Устанавливаем ASCII режим для LIST команды (некоторые серверы требуют этого)
                self._set_ftp_type(ftp, 'A')
                
                def append_line(line):
                    try:
                        # Пытаемся декодировать как UTF-8, latin-1 или другие кодировки
                        if isinstance(line, bytes):
                            # Сначала пробуем UTF-8
                            try:
                                line = line.decode('utf-8')
                            except UnicodeDecodeError:
                                # Если не получается, пробуем latin-1 (который всегда работает)
                                try:
                                    line = line.decode('latin-1')
                                except:
                                    # В крайнем случае используем replace
                                    line = line.decode('utf-8', errors='replace')
                        items.append(line)
                    except Exception as e:
                        # Если совсем не получается, используем замену символов
                        try:
                            if isinstance(line, bytes):
                                line = line.decode('utf-8', errors='replace')
                            items.append(str(line))
                        except:
                            pass  # Пропускаем проблемную строку
                
                ftp.retrlines('LIST', append_line)
            except Exception as e:
                # Если retrlines не работает, пробуем альтернативный метод
                self.logger.warning(f"Ошибка при получении списка файлов в {current_dir}: {e}")
                try:
                    # Пробуем использовать MLSD если доступно
                    try:
                        for item in ftp.mlsd():
                            name, facts = item
                            is_dir = facts.get('type') == 'dir'
                            if name not in ('.', '..'):
                                if is_dir:
                                    new_dir = os.path.join(current_dir, name).replace('\\', '/')
                                    if not self._is_excluded_dir(name, new_dir, exclude_dirs):
                                        try:
                                            ftp.cwd(name)
                                            self._find_files_recursive(ftp, regex, found_files, new_dir, exclude_dirs)
                                            ftp.cwd('..')
                                        except Exception as e2:
                                            self.logger.warning(f"Ошибка при переходе в директорию {name}: {e2}")
                                else:
                                    if regex.search(name):
                                        file_path = os.path.join(current_dir, name).replace('\\', '/')
                                        if file_path.startswith('/'):
                                            file_path = file_path[1:]
                                        found_files.append(file_path)
                                        self.logger.info(f"  ✓ Найден файл [{len(found_files)}]: {file_path}")
                    except:
                        # Если MLSD не работает, пропускаем эту директорию
                        self.logger.warning(f"Не удалось получить список файлов в {current_dir}, пропускаем")
                        return
                except Exception as e2:
                    self.logger.error(f"Критическая ошибка при получении списка файлов в {current_dir}: {e2}")
                    return
            
            for item in items:
                parsed = self._parse_list_line(item)
                if not parsed:
                    continue
                
                name, is_dir = parsed
                
                # Пропускаем служебные директории
                if name in ('.', '..'):
                    continue
                
                if is_dir:
                    # Формируем путь к директории
                    new_dir = os.path.join(current_dir, name).replace('\\', '/')
                    
                    # Проверяем, не исключена ли директория
                    if self._is_excluded_dir(name, new_dir, exclude_dirs):
                        self.logger.info(f"  ⏭ Пропуск исключённой директории: {new_dir}")
                        continue
                    
                    # Рекурсивно ищем в поддиректории
                    try:
                        ftp.cwd(name)
                        self._find_files_recursive(ftp, regex, found_files, new_dir, exclude_dirs)
                        ftp.cwd('..')
                    except Exception as e:
                        self.logger.warning(f"Ошибка при переходе в директорию {name}: {e}")
                else:
                    # Проверяем файл на соответствие шаблону
                    if regex.search(name):
                        file_path = os.path.join(current_dir, name).replace('\\', '/')
                        if file_path.startswith('/'):
                            file_path = file_path[1:]
                        found_files.append(file_path)
                        self.logger.info(f"  ✓ Найден файл [{len(found_files)}]: {file_path}")
        except Exception as e:
            self.logger.error(f"Ошибка при рекурсивном поиске в {current_dir}: {e}")
    
    def _process_file(self, ftp: FTP, remote_path: str, server_name: str, 
                     old_ip: str, new_ip: str, base_dir: str = '') -> bool:
        """
        Обработка одного файла: скачивание, замена IP, загрузка.
        
        Args:
            ftp: Объект FTP
            remote_path: Путь к файлу на сервере (относительно base_dir)
            server_name: Имя сервера (для логирования)
            old_ip: Старый IP-адрес
            new_ip: Новый IP-адрес
            base_dir: Базовая директория на сервере
            
        Returns:
            True если файл был изменён, False иначе
        """
        # Создаём локальный путь с сохранением структуры директорий
        local_path = self.temp_dir / server_name / remote_path
        local_path.parent.mkdir(parents=True, exist_ok=True)
        
        # Формируем полный путь на сервере для скачивания
        if base_dir:
            # Переходим в base_dir перед скачиванием
            try:
                ftp.cwd(base_dir)
            except:
                pass
            # Нормализуем пути: убираем лишние слэши
            base_dir_clean = base_dir.rstrip('/')
            remote_path_clean = remote_path.lstrip('/')
            # Проверяем, не содержит ли remote_path уже base_dir
            base_dir_name = base_dir_clean.lstrip('/')
            if remote_path_clean.startswith(base_dir_name):
                # Путь уже содержит base_dir, используем его как есть (с начальным слэшем)
                full_remote_path = '/' + remote_path_clean if not remote_path_clean.startswith('/') else remote_path_clean
                self.logger.debug(f"Путь уже содержит base_dir, используем: {full_remote_path}")
            else:
                # Объединяем пути
                full_remote_path = f"{base_dir_clean}/{remote_path_clean}".replace('//', '/')
                self.logger.debug(f"Объединяем пути: {base_dir_clean} + {remote_path_clean} = {full_remote_path}")
        else:
            full_remote_path = remote_path.lstrip('/')
        
        self.logger.debug(f"Скачивание файла с полным путём: {full_remote_path}")
        # Скачиваем файл
        self.logger.info(f"  → Скачивание файла...")
        if not self._download_file(ftp, full_remote_path, local_path):
            return False
        
        self.stats['files_downloaded'] += 1
        
        # Читаем содержимое
        self.logger.info(f"  → Анализ содержимого...")
        try:
            with open(local_path, 'r', encoding='utf-8', errors='ignore') as f:
                original_content = f.read()
        except Exception as e:
            self.logger.error(f"Ошибка чтения файла {local_path}: {e}")
            return False
        
        # Определяем старый IP если нужно
        actual_old_ip = old_ip
        if old_ip.lower() == 'auto':
            self.logger.info(f"  → Автоматическое определение IP...")
            found_ip = self._find_ip_in_file(original_content)
            if found_ip:
                actual_old_ip = found_ip
                self.logger.info(f"  → Автоматически определён старый IP: {actual_old_ip}")
            else:
                self.logger.warning(f"  → Не удалось автоматически определить IP в файле {remote_path}")
                return False
        
        # Создаём резервную копию
        self.logger.info(f"  → Создание резервной копии...")
        backup_path = local_path.with_suffix(local_path.suffix + '.backup')
        shutil.copy2(local_path, backup_path)
        self.logger.info(f"  → Резервная копия создана: {backup_path.name}")
        
        # Заменяем IP
        self.logger.info(f"  → Замена IP-адреса {actual_old_ip} → {new_ip}...")
        new_content, replace_count = self._replace_ip(original_content, actual_old_ip, new_ip)
        
        if replace_count == 0:
            self.logger.info(f"  → IP-адрес {actual_old_ip} не найден в файле {remote_path}")
            return False
        
        self.logger.info(f"  → Найдено замен: {replace_count}")
        
        # Сохраняем изменённый файл
        with open(local_path, 'w', encoding='utf-8') as f:
            f.write(new_content)
        
        # Сравниваем с резервной копией
        with open(backup_path, 'r', encoding='utf-8', errors='ignore') as f:
            backup_content = f.read()
        
        diff = list(unified_diff(
            backup_content.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f'{remote_path} (original)',
            tofile=f'{remote_path} (modified)',
            lineterm=''
        ))
        
        if diff:
            self.logger.info(f"Изменения в файле {remote_path}:")
            for line in diff:
                self.logger.info(f"  {line.rstrip()}")
        
        # Загружаем обратно на сервер если не dry-run
        if not self.dry_run:
            self.logger.info(f"  → Загрузка файла на сервер...")
            # Формируем полный путь на сервере (используем тот же путь, что и при скачивании)
            if base_dir:
                # Возвращаемся в base_dir перед загрузкой
                try:
                    ftp.cwd(base_dir)
                except:
                    pass
                # Используем ту же логику нормализации, что и при скачивании
                base_dir_clean = base_dir.rstrip('/')
                remote_path_clean = remote_path.lstrip('/')
                base_dir_name = base_dir_clean.lstrip('/')
                if remote_path_clean.startswith(base_dir_name):
                    # Путь уже содержит base_dir, используем его как есть (с начальным слэшем)
                    full_remote_path = '/' + remote_path_clean if not remote_path_clean.startswith('/') else remote_path_clean
                else:
                    full_remote_path = f"{base_dir_clean}/{remote_path_clean}".replace('//', '/')
            else:
                full_remote_path = remote_path.lstrip('/')
            
            if self._upload_file(ftp, local_path, full_remote_path):
                self.stats['files_uploaded'] += 1
                self.logger.info(f"  → Файл успешно загружен на сервер")
            else:
                return False
        else:
            self.logger.info(f"  → [DRY-RUN] Файл {remote_path} был бы загружен на сервер")
        
        self.stats['files_modified'] += 1
        return True
    
    def _process_server(self, server_config: Dict) -> Dict:
        """
        Обработка одного сервера.
        
        Args:
            server_config: Конфигурация сервера
            
        Returns:
            Словарь с результатами обработки
        """
        server_name = server_config.get('name', server_config.get('host', 'unknown'))
        self.logger.info(f"\n{'='*60}")
        self.logger.info(f"Обработка сервера: {server_name}")
        self.logger.info(f"{'='*60}")
        
        # Подключаемся к серверу
        ftp = self._connect_ftp(server_config)
        if not ftp:
            self.stats['servers_skipped'] += 1
            return {
                'server': server_name,
                'status': 'skipped',
                'files_modified': 0,
                'files_found': 0
            }
        
        try:
            # Параметры из конфигурации
            file_pattern = server_config.get('file_pattern', '.*')
            old_ip = server_config.get('old_ip')
            new_ip = server_config.get('new_ip')
            base_dir = server_config.get('base_dir', '')
            exclude_dirs = server_config.get('exclude_dirs', [])
            
            if not old_ip or not new_ip:
                self.logger.error(f"Не указаны old_ip или new_ip для сервера {server_name}")
                return {
                    'server': server_name,
                    'status': 'error',
                    'files_modified': 0,
                    'files_found': 0
                }
            
            # Ищем файлы
            self.logger.info(f"Поиск файлов по шаблону: {file_pattern}")
            if base_dir:
                self.logger.info(f"Базовая директория: {base_dir}")
            if exclude_dirs:
                self.logger.info(f"Исключаемые директории: {', '.join(exclude_dirs)}")
            
            found_files = self._find_files(ftp, file_pattern, base_dir, exclude_dirs)
            self.stats['files_found'] += len(found_files)
            
            self.logger.info(f"Найдено файлов: {len(found_files)}")
            
            # Обрабатываем каждый файл
            modified_files = []
            total_files = len(found_files)
            if total_files > 0:
                self.logger.info(f"Начинаем обработку {total_files} файлов...")
            
            for idx, file_path in enumerate(found_files, 1):
                self.logger.info(f"\n[{idx}/{total_files}] Обработка файла: {file_path}")
                if self._process_file(ftp, file_path, server_name, old_ip, new_ip, base_dir):
                    modified_files.append(file_path)
                self.logger.info(f"  Прогресс: обработано {idx}/{total_files} файлов")
            
            # Отчёт по серверу
            self.logger.info(f"\n{'='*60}")
            self.logger.info(f"Отчёт по серверу {server_name}:")
            self.logger.info(f"  Найдено файлов: {len(found_files)}")
            self.logger.info(f"  Изменено файлов: {len(modified_files)}")
            if modified_files:
                self.logger.info(f"  Изменённые файлы:")
                for f in modified_files:
                    # Формируем полный путь на сервере
                    full_path = self._get_full_remote_path(f, base_dir)
                    self.logger.info(f"    - {full_path} ({f})")
            
            self.stats['servers_processed'] += 1
            
            return {
                'server': server_name,
                'status': 'success',
                'files_modified': len(modified_files),
                'files_found': len(found_files),
                'modified_files': modified_files
            }
            
        finally:
            try:
                ftp.quit()
            except:
                ftp.close()
    
    def run(self):
        """Запуск обработки всех серверов."""
        self.logger.info("="*60)
        self.logger.info("Запуск FTP-реплейсера")
        self.logger.info("="*60)
        
        if self.dry_run:
            self.logger.info("РЕЖИМ DRY-RUN: изменения не будут применены")
        
        # Создаём временную директорию
        self._create_temp_dir()
        
        # Обрабатываем каждый сервер
        servers = self.config.get('servers', [])
        if not servers:
            self.logger.error("В конфигурации не найдено серверов")
            return
        
        results = []
        for server_config in servers:
            result = self._process_server(server_config)
            results.append(result)
        
        # Итоговый отчёт
        self.logger.info("\n" + "="*60)
        self.logger.info("ИТОГОВЫЙ ОТЧЁТ")
        self.logger.info("="*60)
        self.logger.info(f"Обработано серверов: {self.stats['servers_processed']}")
        self.logger.info(f"Пропущено серверов: {self.stats['servers_skipped']}")
        self.logger.info(f"Найдено файлов: {self.stats['files_found']}")
        self.logger.info(f"Скачано файлов: {self.stats['files_downloaded']}")
        self.logger.info(f"Изменено файлов: {self.stats['files_modified']}")
        if not self.dry_run:
            self.logger.info(f"Загружено файлов: {self.stats['files_uploaded']}")
        self.logger.info(f"Ошибок: {self.stats['errors']}")
        self.logger.info(f"\nВременная директория сохранена: {self.temp_dir}")
        self.logger.info("Обработка завершена")


def main():
    """Главная функция."""
    parser = argparse.ArgumentParser(
        description='Скрипт для автоматической замены IP-адресов в файлах на FTP-серверах'
    )
    parser.add_argument(
        'config',
        help='Путь к конфигурационному файлу (JSON)'
    )
    parser.add_argument(
        '-l', '--log',
        default='ftp_replace.log',
        help='Путь к файлу логов (по умолчанию: ftp_replace.log)'
    )
    parser.add_argument(
        '-d', '--dry-run',
        action='store_true',
        help='Режим тестирования без применения изменений'
    )
    
    args = parser.parse_args()
    
    replacer = FTPReplacer(args.config, args.log, args.dry_run)
    replacer.run()


if __name__ == '__main__':
    main()

