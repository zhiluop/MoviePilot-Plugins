import base64
import re
import os
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote_to_bytes, urljoin
import requests
from datetime import datetime, timedelta
import pytz
from typing import Any, Callable, List, Dict, Tuple, Optional
from app.core.event import eventmanager, Event
from app.schemas.types import EventType, MessageChannel, NotificationType
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from app.log import logger
from app.plugins import _PluginBase
from app.core.config import settings
from app.helper.cookiecloud import CookieCloudHelper

from cloakbrowser import launch_context

class WeWorkIPPW(_PluginBase):
    # 插件名称
    plugin_name = "企微配置IP Cloak版"
    # 插件描述
    plugin_desc = "定时获取最新动态公网IP，配置到企业微信应用的可信IP列表里。适配MoviePilot V2 CloakBrowser内核。"
    # 插件图标
    plugin_icon = "https://github.com/suraxiuxiu/MoviePilot-Plugins/blob/main/icons/micon.png?raw=true"
    # 插件版本
    plugin_version = "2.5.7"
    # 插件作者
    plugin_author = "zhiluop"
    # 作者主页
    author_url = "https://github.com/zhiluop/MoviePilot-Plugins"
    # 插件配置项ID前缀
    plugin_config_prefix = "weworkippw_"
    # 加载顺序
    plugin_order = 20
    # 可使用的用户级别
    auth_level = 2

    script_path = os.path.abspath(__file__)
    script_dir = os.path.dirname(script_path)
    qr_path = 'QR.png'
    qr_path = os.path.join(script_dir, qr_path)
    if os.path.exists(qr_path):
        os.remove(qr_path)
    #匹配ip地址的正则
    _ip_pattern = r'\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b'
    #获取ip地址的网址列表
    _ip_urls = ["https://myip.ipip.net", "https://ddns.oray.com/checkip", "https://ip.3322.net","https://4.ipw.cn"]
    #当前ip地址
    _current_ip_address = '192.168.1.1'
    #企业微信应用管理地址
    _wechatUrl=f'https://work.weixin.qq.com/wework_admin/frame#/apps/modApiApp/00000000000'
    _urls = []
    #登录cookie
    _cookie_header = ""
    # 从CookieCloud或内置登录获取的cookie
    _cookie_from_CC = ""
    # 发送二维码给指定成员,为空则发送给全部成员
    _qr_send_users = ""
    #覆盖已填写的IP,设置FALSE则添加新IP到已有IP列表里
    _overwrite = True

    #使用CookieCloud开关
    _use_cookiecloud = True
    #cookie有效检测
    _cookie_valid = False
    #IP更改成功状态,防止检测IP改动但cookie失效的时候_current_ip_address已经更新成新IP导致后面刷新cookie也没有更改企微IP
    _ip_changed = False
    # 刷新cookie间隔时间,默认5分钟,太久会导致cookie失效
    _refresh_cron = "*/5 * * * *"
    # 状态通知时间 
    _status_cron = "0 * * * *"
    #检测IP时间
    _check_cron = "*/11 * * * *"
    _enabled = False
    _onlyonce = False
    _cookiecloud = CookieCloudHelper()
    _code = 0
    _pattern = r"^#\d{6}$"
    #cookie失效后定时唤起登录  如果关闭则手动调用登录
    _schedule_login = False
    _driver = None
    # 定时器
    _scheduler: Optional[BackgroundScheduler] = None
    # 插件运行态与登录任务控制
    _service_active = False
    _login_thread: Optional[threading.Thread] = None
    _login_lock = threading.RLock()
    _login_cancel_event = threading.Event()
    _login_code_waiting = threading.Event()
    _login_code_generation: Optional[int] = None
    _login_generation = 0
    # CloakBrowser/Playwright同步API必须避开MoviePilot的asyncio事件循环线程。
    # Chromium异常退出后，Playwright同步上下文可能污染当前线程；每次任务使用全新线程隔离。
    _browser_thread_local = threading.local()

    def _run_browser_task(self, callback: Callable[..., Any], *args, **kwargs) -> Any:
        if getattr(self._browser_thread_local, "active", False):
            return callback(*args, **kwargs)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="weworkippw-browser") as executor:
            future = executor.submit(self._run_browser_callback, callback, *args, **kwargs)
            return future.result()

    def _run_browser_callback(self, callback: Callable[..., Any], *args, **kwargs) -> Any:
        self._browser_thread_local.active = True
        try:
            return callback(*args, **kwargs)
        finally:
            self._browser_thread_local.active = False

    def _can_run_service(self) -> bool:
        return bool(self._enabled and self._service_active)

    def _is_login_cancelled(self, login_generation: Optional[int] = None) -> bool:
        return (
            self._login_cancel_event.is_set()
            or not self._can_run_service()
            or (login_generation is not None and login_generation != self._login_generation)
        )

    def _clear_login_code_wait(self, login_generation: Optional[int] = None) -> None:
        with self._login_lock:
            if (
                login_generation is not None
                and self._login_code_generation != login_generation
            ):
                return
            self._code = 0
            self._login_code_generation = None
            self._login_code_waiting.clear()

    def _begin_login_code_wait(self, login_generation: Optional[int]) -> None:
        with self._login_lock:
            self._code = 0
            self._login_code_generation = login_generation
            self._login_code_waiting.set()

    def _accept_login_code(self, code: str) -> bool:
        with self._login_lock:
            if (
                not self._login_code_waiting.is_set()
                or self._login_code_generation != self._login_generation
            ):
                return False
            self._code = code
            return True

    def _close_driver(self) -> None:
        if self._driver:
            self._close_browser_context(self._driver)
            self._driver = None

    @staticmethod
    def _close_browser_context(context) -> None:
        try:
            context.close()
        except Exception as err:
            logger.warning(f"关闭企业微信浏览器上下文失败: {err}")

    @staticmethod
    def _is_transient_browser_error(err: Exception) -> bool:
        error_text = str(err)
        transient_markers = [
            "BrowserType.launch",
            "Target page, context or browser has been closed",
            "Playwright Sync API inside the asyncio loop",
            "Please use the Async API instead",
            "SIGSEGV",
            "Timeout",
        ]
        return any(marker in error_text for marker in transient_markers)

    @staticmethod
    def _launch_browser_context(headless: bool = True):
        context = launch_context(
            headless=headless,
            args=["--lang=zh-CN"],
            humanize=settings.CLOAKBROWSER_HUMANIZE,
            human_preset=settings.CLOAKBROWSER_HUMAN_PRESET,
        )
        context.set_extra_http_headers({
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.1"
        })
        return context

    @staticmethod
    def _context_cookies(context, url: str = None):
        if url:
            try:
                return context.cookies(url)
            except TypeError:
                pass
        return context.cookies()

    @staticmethod
    def _get_login_qr_url(page):
        qr_selectors = [
            ".qrcode_login_img",
            "img.qrcode_login_img",
            "img[src*='qrcode']",
            "img[src*='qr']",
            "img[src*='wwqrlogin']",
            "img[src*='login']",
            "canvas",
        ]
        iframe_selectors = [
            'iframe[src*="login_qrcode"]',
            'iframe[src*="wwqrlogin"]',
            "#wx_reg iframe",
            "iframe",
        ]

        for _ in range(40):
            for frame in WeWorkIPPW._iter_login_frames(page, iframe_selectors):
                qr_url = WeWorkIPPW._find_qr_url_in_frame(
                    frame,
                    WeWorkIPPW._safe_frame_url(frame, page.url),
                    qr_selectors
                )
                if qr_url:
                    return qr_url
            page.wait_for_timeout(500)

        diagnostics = WeWorkIPPW._qr_page_diagnostics(page, iframe_selectors)
        raise ValueError(f"未找到登录二维码图片，页面结构: {diagnostics}")

    @staticmethod
    def _iter_login_frames(page, iframe_selectors: List[str]):
        yielded = []
        for selector in iframe_selectors:
            try:
                elements = page.query_selector_all(selector)
            except Exception:
                continue
            for element in elements or []:
                try:
                    frame = element.content_frame()
                except Exception:
                    frame = None
                if frame and frame not in yielded:
                    yielded.append(frame)
                    yield frame
        if page not in yielded:
            yield page

    @staticmethod
    def _safe_frame_url(frame, fallback_url: str) -> str:
        try:
            return frame.url or fallback_url
        except Exception:
            return fallback_url

    @staticmethod
    def _find_qr_url_in_frame(frame, base_url: str, qr_selectors: List[str]) -> Optional[str]:
        for selector in qr_selectors:
            try:
                element = frame.query_selector(selector)
            except Exception:
                continue
            if not element:
                continue
            if selector == "canvas":
                try:
                    data_url = element.evaluate(
                        "(canvas) => canvas.toDataURL && canvas.toDataURL('image/png')"
                    )
                except Exception:
                    data_url = ""
                if data_url and data_url.startswith("data:image/"):
                    return data_url
                continue
            qr_src = element.get_attribute("src")
            if qr_src:
                return urljoin(base_url, qr_src)
        return None

    @staticmethod
    def _qr_page_diagnostics(page, iframe_selectors: List[str]) -> str:
        details = {
            "url": "",
            "iframes": [],
            "images": [],
        }
        try:
            details["url"] = page.url
        except Exception:
            pass
        try:
            iframe_elements = []
            for selector in iframe_selectors:
                iframe_elements.extend(page.query_selector_all(selector) or [])
            seen = set()
            for element in iframe_elements[:8]:
                src = element.get_attribute("src") or ""
                if src in seen:
                    continue
                seen.add(src)
                details["iframes"].append(src[:160])
        except Exception:
            pass
        try:
            for img in (page.query_selector_all("img") or [])[:12]:
                src = img.get_attribute("src") or ""
                if src:
                    details["images"].append(src[:160])
        except Exception:
            pass
        return str(details)

    @staticmethod
    def _save_qr_image(qr_url: str, qr_path: str) -> bool:
        if qr_url.startswith("data:image/"):
            try:
                header, payload = qr_url.split(",", 1)
                image_bytes = (
                    base64.b64decode(payload)
                    if ";base64" in header.lower()
                    else unquote_to_bytes(payload)
                )
                with open(qr_path, "wb") as file:
                    file.write(image_bytes)
                return True
            except Exception as err:
                logger.warning(f"保存data URL二维码失败: {err}")
                return False
        try:
            response = requests.get(qr_url, timeout=10)
        except Exception as err:
            logger.warning(f"下载二维码图片失败: {err}")
            return False
        if response.status_code != 200:
            logger.warning(f"下载二维码图片失败，HTTP状态码: {response.status_code}")
            return False
        with open(qr_path, "wb") as file:
            file.write(response.content)
        return True

    def _is_login_success(self, page) -> bool:
        success_selectors = [
            'div.app_card_operate.js_show_ipConfig_dialog',
            "//div[contains(@class, 'js_show_ipConfig_dialog')]//a[contains(@class, '_mod_card_operationLink')]",
            '#_hmt_click > div.index_colRight > div > div.index_info > div > a',
            '#_hmt_click > div.index_colLeft > div.index_greeting.index_explore_text > div:nth-child(1)',
        ]
        for selector in success_selectors:
            try:
                element = page.wait_for_selector(selector, timeout=1000)
                if element:
                    return True
            except Exception:
                continue
        return False

    def _handle_mobile_confirm(
        self,
        page,
        login_generation: Optional[int] = None,
        channel=MessageChannel.Wechat,
        userid=None
    ) -> bool:
        try:
            captcha_panel = page.wait_for_selector('.receive_captcha_panel', timeout=1000)
        except Exception:
            return False
        if not captcha_panel:
            return False
        self._begin_login_code_wait(login_generation)
        self.post_message(channel=channel, mtype=NotificationType.Plugin, title="检测到登录验证，请发送 /weworkippw_code 123456，两分钟后超时。关闭智能助手或加 /noai 前缀时，仍可发送 #123456", userid=userid)
        logger.info("检测到登录验证，进入验证流程")
        try:
            wait_code_time = 0
            while wait_code_time <= 120:
                if self._is_login_cancelled(login_generation):
                    logger.info("企业微信登录验证任务已取消")
                    return False
                if self._code:
                    input_element = page.locator('.inner_input')
                    input_element.type(self._code)
                    confirm_button = page.wait_for_selector('.confirm_btn', timeout=5000)
                    confirm_button.click()
                    self._clear_login_code_wait(login_generation)
                    page.wait_for_timeout(3000)
                    return self._is_login_success(page)
                time.sleep(2)
                wait_code_time += 2
            raise ValueError("验证超时,终止本次登录")
        finally:
            self._clear_login_code_wait(login_generation)

    def _wait_for_login_success(
        self,
        page,
        timeout: int = 90,
        login_generation: Optional[int] = None,
        channel=MessageChannel.Wechat,
        userid=None
    ) -> bool:
        logger.info(f"等待用户 {timeout} 秒内扫码登录企业微信")
        for _ in range(timeout):
            if self._is_login_cancelled(login_generation):
                logger.info("企业微信登录任务已取消")
                return False
            if self._is_login_success(page):
                return True
            if self._handle_mobile_confirm(
                page,
                login_generation=login_generation,
                channel=channel,
                userid=userid
            ):
                return True
            page.wait_for_timeout(1000)
        return False

    def init_plugin(self, config: dict = None):
        # 清空配置
        self._wechatUrl = ''
        self._cookie_header = ""
        self._qr_send_users = ""
        self._cookie_from_CC = ""
        self._overwrite = True
        self._use_cookiecloud = True
        self._cookie_valid = False
        self._ip_changed = True
        self._urls = []
        if config:
            self._enabled = config.get("enabled")
            self._check_cron = config.get("cron")
            self._status_cron = config.get("status_cron")
            self._onlyonce = config.get("onlyonce")
            self._wechatUrl = config.get("wechatUrl")
            self._cookie_header = config.get("cookie_header")
            self._qr_send_users = config.get("qr_send_users")
            self._cookie_from_CC = config.get("cookie_from_CC")
            self._overwrite = config.get("overwrite")
            self._current_ip_address = config.get("current_ip_address")
            self._use_cookiecloud = config.get("use_cookiecloud")
            self._schedule_login = config.get("schedule_login")
            self._cookie_valid = config.get("cookie_valid")
            self._ip_changed = config.get("ip_changed")
        self._clear_login_code_wait()
        self._urls = self._wechatUrl.split(',')
        if self._ip_changed == None:
            self._ip_changed = True
        if self._cookie_valid == None:
            self._cookie_valid = False
        if self._use_cookiecloud == None:
            self._use_cookiecloud = True
        if self._overwrite == None:
            self._overwrite = True
        if self._schedule_login == None:
            self._schedule_login = False
        if self._status_cron == None:
            self._status_cron = "0 * * * *"
        if self._check_cron == None:
           self._check_cron = "*/11 * * * *"
        # 停止现有任务
        self.stop_service()
        self._service_active = bool(self._enabled or self._onlyonce)

        if self._service_active:
            self._login_cancel_event.clear()
            # 定时服务
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)       
            # 运行一次定时服务
            if self._onlyonce:
                logger.info("立即检测公网IP")
                self._scheduler.add_job(
                    func=self.check,
                    trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                    + timedelta(seconds=3),
                    name="检测公网IP",
                )
                # 关闭一次性开关
                self._onlyonce = False

            if not self._cookie_valid:
                    self._scheduler.add_job(
                        func=self.refresh_cookie,
                        trigger="date",
                        run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                        + timedelta(seconds=1),
                        name="插件初始化检测到缓存失效"
                    )
            else:
                self.create_refresh_job()

            if not self._schedule_login:
                self._scheduler.add_job(
                            func=self.send_cookie_status,
                            trigger=CronTrigger.from_crontab(self._status_cron),
                            name="cookie失效通知",
                            id="send_status"
                        )
                if not self._cookie_valid:
                    self._scheduler.add_job(
                    func=self.send_cookie_status,
                    trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                    + timedelta(seconds=3),
                    name="初始化检测失效通知",
                )
            # 启动任务
            if self._scheduler.get_jobs():
                self._scheduler.print_jobs()
                self._scheduler.start()
        #self.refresh_cookie()
        self.__update_config()

    @eventmanager.register(EventType.PluginAction)
    def check(self, event: Event = None):
        """
        检测函数
        """
        if not self._can_run_service():
            logger.error("插件未开启")
            return

        if event:
            event_data = event.event_data
            if not event_data:
                return
            if event_data.get("action") == "weworkippw_login":
                self._handle_login_request(event)
                return
            if event_data.get("action") == "weworkippw_code":
                self._handle_login_code(event)
                return
            if event_data.get("action") != "weworkippw":
                return
            logger.info("收到命令，开始检测公网IP ...")
            self.post_message(channel=event_data.get("channel"),
                              title="开始检测公网IP ...",
                              userid=event_data.get("user"))

        logger.info("开始检测公网IP")
        if self.CheckIP():
            self.ChangeIP()
            self.__update_config()

        logger.info("检测公网IP完毕")
        if event:
            self.post_message(channel=event.event_data.get("channel"),
                              title="检测公网IP完毕",
                              userid=event.event_data.get("user"))
        
    def CheckIP(self):
        if not self._cookie_valid:
            logger.error("cookie以过期,跳过IP检测")
            return False
        if not self._ip_changed:  # 上次IP变更没有改动到企微 再次请求该IP
            return True
        for url in self._ip_urls:
            ip_address = self.get_ip_from_url(url)
            if ip_address != "获取IP失败":
                logger.info(f"IP获取成功: {url}: {ip_address}")
                break
            else:
                logger.error(f"请求网址失败: {url}")
        if ip_address == "获取IP失败":
            logger.error("获取IP失败") 
            return False      
        if ip_address != self._current_ip_address:
            logger.info("检测到IP变化")
            self._current_ip_address = ip_address
            self._ip_changed = False
            return True
        else:
            # logger.info("公网IP未变化")
            return False

    def get_ip_from_url(self, url):
        try:
            # 发送 GET 请求
            response = requests.get(url)

            # 检查响应状态码是否为 200
            if response.status_code == 200:
                # 解析响应 JSON 数据并获取 IP 地址
                ip_address = re.search(self._ip_pattern, response.text)
                if ip_address:
                    return ip_address.group()
                else:
                    return "获取IP失败"
            else:
                return "获取IP失败"
        except Exception as e:
            logger.warning(f"{url}获取IP失败,Error: {e}")
            return "获取IP失败"
            
    def ChangeIP(self):
        if not self._can_run_service():
            logger.info("插件未启用，跳过企业微信可信IP变更")
            return
        return self._run_browser_task(self._change_ip_impl)

    def _change_ip_impl(self):
        logger.info("开始请求企业微信管理更改可信IP")
        if not self.check_connect():
            logger.error("网络连接失败,跳过本次更改IP")
            return
        context = None
        try:
            context = self._launch_browser_context(headless=True)
            cookie = self.get_cookie()
            if cookie == '':
                logger.error('cookie为空,请检查CC配置和插件手动填写项')
                self._cookie_valid = False
                return
            context.add_cookies(cookie)
            page = context.new_page()
            page.goto(self._urls[0])
            time.sleep(1)
            login = page.locator('.login_stage_title_text')
            # 检查登录元素是否可见
            if login.is_visible():
                logger.info("cookie失效,请重新获取")
                self._cookie_valid = False
                return
            else:
                logger.info("加载企微管理界面成功")
                self._cookie_valid = True
            for index, url in enumerate(self._urls):
                logger.info(f"正在更改第{index+1}个应用的可信IP")
                page.goto(url)
                page.wait_for_selector('div.app_card_operate.js_show_ipConfig_dialog')
                page.locator('div.app_card_operate.js_show_ipConfig_dialog').click()
                page.wait_for_selector('textarea.js_ipConfig_textarea')
                input_area = page.locator('textarea.js_ipConfig_textarea')
                confirm = page.locator('.js_ipConfig_confirmBtn')
                existing_ip = input_area.input_value()
                if self._overwrite:
                    input_area.fill(self._current_ip_address)
                else:
                    input_area.fill(f'{existing_ip};{self._current_ip_address}')
                confirm.click()
                time.sleep(1)
                logger.info(f"更改第{index+1}个应用的可信IP成功")
            self._ip_changed = True
        except Exception as e:
            logger.error(f"更改可信IP失败:{e}")
        finally:
            if context:
                self._close_browser_context(context)
    
    def refresh_cookie(self,_login=True):
        if not self._can_run_service():
            logger.info("插件未启用，跳过企业微信缓存刷新")
            return
        return self._run_browser_task(self._refresh_cookie_impl, _login=_login)

    def _refresh_cookie_impl(self,_login=True):
        logger.info("开始刷新企业微信缓存")
        if not self.check_connect():
            logger.error("网络连接失败,跳过本次缓存保活")
            return
        context = None
        try:
            context = self._launch_browser_context(headless=True)
            cookie = self.get_cookie()
            if cookie == '' or cookie == ['']:
                logger.error('cookie为空,请检查CC配置和插件手动填写项')
                self._cookie_valid = False
                if self._schedule_login:
                    if self._scheduler.get_job("refresh_cookie"):
                        self._scheduler.remove_job("refresh_cookie")
                    if not self._scheduler.get_job("wwlogin") and _login:
                        self.create_login_job()
                else:
                    if not self._scheduler.get_job("refresh_cookie"):
                        self.create_refresh_job()
                return
            context.add_cookies(cookie)
            page = context.new_page()
            page.goto(self._urls[0])
            time.sleep(2)
            login = page.locator('.login_stage_title_text')
            # 检查登录元素是否可见
            if login.is_visible():
                logger.info("cookie失效,请重新获取")
                self._cookie_valid = False
                if self._schedule_login:
                    if self._scheduler.get_job("refresh_cookie"):
                        self._scheduler.remove_job("refresh_cookie")
                    if not self._scheduler.get_job("wwlogin") and _login:
                        self.create_login_job()
                else:
                    if not self._scheduler.get_job("refresh_cookie"):
                        self.create_refresh_job()
            else:
                logger.info("cookie有效校验成功")
                self._cookie_valid = True
            self.__update_config()
        except Exception as e:
                logger.error(f"cookie校验失败:{e}") 
                if self._is_transient_browser_error(e):
                    logger.info("浏览器或网络临时异常，保留上次cookie状态，等待下次刷新")
                else:
                    self._cookie_valid = False
                self.__update_config()   
        finally:
            if context:
                self._close_browser_context(context)
    
    def parse_cookie_header(self,cookie_header):
        try:
            cookies = []
            for cookie in cookie_header.split(';'):
                name, value = cookie.strip().split('=', 1)
                cookies.append({
                    'name': name,
                    'value': value,
                    'domain': '.work.weixin.qq.com',
                    'path': '/'
                })
            return cookies
        except Exception as e:
            logger.error(f"cookie转换失败,可能格式错误:{e}") 
            logger.error(f"当前cookie:{cookie_header}") 
            self._cookie_valid = False
            return ''
    
    def get_cookie(self):
        cookie_header = ''
        try:
            if self._cookie_valid:
                return self._cookie_from_CC
            if self._use_cookiecloud:
                logger.info("尝试从CookieCloud同步企微cookie ...")
                cookies, msg = self._cookiecloud.download()
                if not cookies:
                    logger.error(f"CookieCloud获取cookie失败,将使用手动配置cookie,失败原因：{msg}")
                    cookie_header = self._cookie_header
                else:
                    for domain, cookie in cookies.items():
                        if domain == ".work.weixin.qq.com":
                            cookie_header = cookie
                            break
                    if cookie_header == '':
                        cookie_header = self._cookie_header
            else:                
                cookie_header = self._cookie_header
            if cookie_header == '' or cookie_header == None:
                logger.error("未获取到任何cookie")
                return ''
            cookie = self.parse_cookie_header(cookie_header)
            if cookie == '':
                return ''
            self._cookie_from_CC = cookie
            self.__update_config()
            return cookie
        except Exception as e:
                logger.error(f"获取cookie失败:{e}") 
                return cookie_header

    def login(self):
        self._start_login_async()

    def _handle_login_request(self, event: Event = None):
        event_data = event.event_data if event else {}
        channel = event_data.get("channel") or MessageChannel.Wechat
        userid = event_data.get("user") or self._qr_send_users
        if self._cookie_valid:
            self.post_message(
                channel=channel,
                mtype=NotificationType.Plugin,
                title="缓存有效，无需登录",
                userid=userid
            )
            return
        self._start_login_async(channel=channel, userid=userid)

    def _handle_login_code(self, event: Event):
        event_data = event.event_data
        code = str(event_data.get("arg_str") or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            logger.warning("收到无效的企业微信登录验证码")
            self.post_message(
                channel=event_data.get("channel") or MessageChannel.Wechat,
                mtype=NotificationType.Plugin,
                title="验证码格式错误",
                text="请发送 /weworkippw_code 123456",
                userid=event_data.get("user") or self._qr_send_users
            )
            return
        if not self._accept_login_code(code):
            self.post_message(
                channel=event_data.get("channel") or MessageChannel.Wechat,
                mtype=NotificationType.Plugin,
                title="当前未等待登录验证码",
                text="请先完成扫码并在手机验证页面出现后再发送验证码。",
                userid=event_data.get("user") or self._qr_send_users
            )
            return
        logger.info("从MP应用收到验证码")

    def _start_login_async(self, channel=MessageChannel.Wechat, userid=None):
        if not self._can_run_service():
            logger.info("插件未启用，跳过企业微信登录")
            return
        with self._login_lock:
            if self._login_thread and self._login_thread.is_alive():
                logger.info("企业微信登录任务正在进行，跳过重复触发")
                self.post_message(
                    channel=channel,
                    mtype=NotificationType.Plugin,
                    title="企业微信登录中",
                    text="已有登录二维码等待扫码，请先完成当前登录或等待超时。",
                    userid=userid
                )
                return
            self._login_cancel_event.clear()
            self._clear_login_code_wait()
            self._login_generation += 1
            login_generation = self._login_generation
            self._login_thread = threading.Thread(
                target=self._login_thread_entry,
                args=(login_generation, channel, userid),
                name="weworkippw-login",
                daemon=True
            )
            self._login_thread.start()

    def _login_thread_entry(self, login_generation: int, channel, userid):
        try:
            self._run_browser_task(
                self._login_impl,
                login_generation=login_generation,
                channel=channel,
                userid=userid
            )
        finally:
            with self._login_lock:
                if login_generation == self._login_generation:
                    self._login_thread = None

    def _login_impl(
        self,
        login_generation: Optional[int] = None,
        channel=MessageChannel.Wechat,
        userid=None
    ):
        userid = userid or self._qr_send_users
        if self._is_login_cancelled(login_generation):
            logger.info("企业微信登录任务已取消")
            return
        logger.info("开始登录企业微信")
        self.post_message(channel=channel, mtype=NotificationType.Plugin, title="开始登录企业微信", userid=userid)
        logger.info("进行一次缓存检测")
        self.refresh_cookie(_login = False)
        if self._is_login_cancelled(login_generation):
            logger.info("企业微信登录任务已取消")
            return
        if self._cookie_valid:
            logger.info("已使用其他有效缓存,跳过登录")
            if not self._scheduler.get_job("refresh_cookie"):
                self.create_refresh_job()
            if self._scheduler.get_job("wwlogin"):
                self._scheduler.remove_job("wwlogin")
            return
        context = None
        try:
            context = self._launch_browser_context(headless=True)
            self._driver = context
            try:
                page = context.new_page()
                page.goto(self._urls[0])
                absolute_url = self._get_login_qr_url(page)
                self.post_message(channel=channel, mtype=NotificationType.Plugin, title="点击扫描二维码登录企业微信", image=absolute_url, link=absolute_url, userid=userid)
                if self._save_qr_image(absolute_url, self.qr_path):
                    logger.info("打开插件详情扫描二维码登录企业微信")
                else:
                    logger.info("无法保存二维码图片，请使用通知中的二维码链接扫码")
                try:
                    login_success = self._wait_for_login_success(
                        page,
                        login_generation=login_generation,
                        channel=channel,
                        userid=userid
                    )
                    if self._is_login_cancelled(login_generation):
                        logger.info("企业微信登录任务已取消")
                        return
                    if not login_success:
                        raise ValueError("等待扫描超时")
                    cookies = self._context_cookies(context)
                    if not cookies:
                        raise ValueError("登录成功后未从浏览器上下文读取到cookie")
                    cookies2 = ';'.join([f"{cookie['name']}={cookie['value']}" for cookie in cookies])
                    self._cookie_from_CC = self.parse_cookie_header(cookies2)
                    self._cookie_valid = True
                    self.post_message(channel=channel, mtype=NotificationType.Plugin, title="登录企业微信成功", userid=userid)
                    logger.info("登录企业微信成功")
                    if not self._scheduler.get_job("refresh_cookie"):
                        self.create_refresh_job()
                    if self._scheduler.get_job("wwlogin"):
                        self._scheduler.remove_job("wwlogin")
                except Exception as e:
                    logger.error(f"登录超时:{e}")
                    self.login_fail(channel=channel, userid=userid)
            except Exception as e:
                logger.error(f"登录失败:{e}")
                self.login_fail(channel=channel, userid=userid)
            self.__update_config()
            if os.path.exists(self.qr_path):
                os.remove(self.qr_path)
        except Exception as e:
                logger.error(f"登录失败:{e}")
                self.login_fail(channel=channel, userid=userid)
        finally:
            if context:
                self._close_browser_context(context)
            self._driver = None
    
    def create_refresh_job(self):
        logger.info("创建定时刷新企业微信缓存任务")
        try:
                self._scheduler.add_job(
                    func=self.refresh_cookie,
                    trigger=CronTrigger.from_crontab(self._refresh_cron),
                    name="延续企业微信cookie有效时间",
                    id="refresh_cookie",
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                )
        except Exception as err:
                logger.error(f"定时刷新企业微信缓存任务配置错误：{err}")
                self.systemmessage.put(f"定时刷新企业微信缓存任务配置错误：{err}")
        
    def create_login_job(self):
        logger.info("唤起企业微信登录任务")
        try:
                self._scheduler.add_job(
                    func=self.login,
                    trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                    + timedelta(seconds=5),
                    name="唤起企业微信登录",
                    id="wwlogin",
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                )
        except Exception as err:
                logger.error(f"定时唤起企业登录任务配置错误：{err}")
                self.systemmessage.put(f"定时唤起企业登录配置错误：{err}")

    def login_fail(self, channel=MessageChannel.Wechat, userid=None):
        if not self._can_run_service():
            logger.info("插件未启用，跳过登录失败通知")
            return
        self._cookie_valid = False
        userid = userid or self._qr_send_users
        if self._schedule_login:
            self.post_message(channel=channel, mtype=NotificationType.Plugin, title="登录失败", text="已开启自动登录，即将开始下一轮登录。", userid=userid)
            self.create_login_job()
        else:
            self.post_message(
                channel=channel,
                mtype=NotificationType.Plugin,
                title="登录失败",
                text="如需再次登录，请发送\n/weworkippw_login\n关闭智能助手或加 /noai 前缀时，仍可发送 #登录企业微信",
                userid=userid
            )
            
    def check_connect(self):
        try:
            response = requests.get(self._urls[0], timeout=10)
            if response.status_code == 200:
                return True
            else:
                return False
        except requests.exceptions.RequestException as e:
            logger.error(f"连接失败: {e}")
            return False
                
    def __update_config(self):
        """
        更新配置
        """
        self.update_config(
            {
                "enabled": self._enabled,
                "onlyonce": self._onlyonce,
                "cron": self._check_cron,
                "wechatUrl": self._wechatUrl,
                "cookie_header": self._cookie_header,
                "qr_send_users": self._qr_send_users,
                "cookie_from_CC": self._cookie_from_CC,
                "overwrite": self._overwrite,
                "current_ip_address": self._current_ip_address,
                "use_cookiecloud": self._use_cookiecloud,
                "cookie_valid": self._cookie_valid,
                "ip_changed": self._ip_changed,
                "schedule_login": self._schedule_login,
                "status_cron":self._status_cron
            }
        )

    @eventmanager.register(EventType.UserMessage)
    def receive_message(self, event: Event):
        if not self._can_run_service():
            return
        text = event.event_data.get("text")
        if re.match(self._pattern, text):
            code = text[1:]
            if not self._accept_login_code(code):
                self.post_message(
                    channel=event.event_data.get("channel") or MessageChannel.Wechat,
                    mtype=NotificationType.Plugin,
                    title="当前未等待登录验证码",
                    text="请先完成扫码并在手机验证页面出现后再发送验证码。",
                    userid=event.event_data.get("user") or self._qr_send_users
                )
                return
            logger.info(f"从MP应用收到验证码：{code}")
            return
        if text == "#登录企业微信":
            self._handle_login_request(event)

    def send_cookie_status(self):
        if self._can_run_service() and not self._cookie_valid:
            self.post_message(
                channel=MessageChannel.Wechat,
                mtype=NotificationType.Plugin,
                title="企业微信Cookie失效",
                text="发送下述指令唤起一次登录\n/weworkippw_login\n关闭智能助手或加 /noai 前缀时，仍可发送 #登录企业微信",
                userid=self._qr_send_users
            )

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        定义远程控制命令
        :return: 命令关键字、事件、描述、附带数据
        """
        return [{
            "cmd": "/weworkippw",
            "event": EventType.PluginAction,
            "desc": "微信应用检测动态IP",
            "category": "",
            "data": {
                "action": "weworkippw"
            }
        }, {
            "cmd": "/weworkippw_login",
            "event": EventType.PluginAction,
            "desc": "登录企业微信",
            "category": "",
            "data": {
                "action": "weworkippw_login"
            }
        }, {
            "cmd": "/weworkippw_code",
            "event": EventType.PluginAction,
            "desc": "提交企业微信登录验证码",
            "category": "",
            "data": {
                "action": "weworkippw_code"
            }
        }]

    def get_service(self) -> List[Dict[str, Any]]:
        """
        注册插件公共服务
        [{
            "id": "服务ID",
            "name": "服务名称",
            "trigger": "触发器：cron/interval/date/CronTrigger.from_crontab()",
            "func": self.xxx,
            "kwargs": {} # 定时器参数
        }]
        """
        if self._can_run_service() and self._check_cron:
            return [{
                "id": "WeWorkIPPW",
                "name": "微信应用自动配置动态公网IP",
                "trigger": CronTrigger.from_crontab(self._check_cron),
                "func": self.check,
                "kwargs": {}
            }]
        return []
            
    def get_api(self) -> List[Dict[str, Any]]:
        pass

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "onlyonce",
                                            "label": "立即检测一次IP",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "overwrite",
                                            "label": "覆盖模式",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "use_cookiecloud",
                                            "label": "使用CookieCloud获取cookie",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "schedule_login",
                                            "label": "自动登录",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cron",
                                            "label": "检测IP周期",
                                            "placeholder": "*/11 * * * *",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "status_cron",
                                            "label": "Cookie失效通知周期 仅在关闭自动登录时生效",
                                            "placeholder": "0 * * * *",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "cookie_header",
                                            "label": "非必填项:COOKIE",
                                            "rows": 1,
                                            "placeholder": "非必须填写项。手动提取HeaderString格式的Cookie，仅在未使用CC和内置登录的情况下使用。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "wechatUrl",
                                            "label": "必填项:MP应用网址",
                                            "rows": 2,
                                            "placeholder": "企业微信应用的管理网址 多个地址用,分隔 地址类似于https://work.weixin.qq.com/wework_admin/frame#/apps/modApiApp/00000000000",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "qr_send_users",
                                            "label": "非必填项:指定企业微信成员ID接收登录二维码,不填则发送给所有成员",
                                            "rows": 2,
                                            "placeholder": "ID查看路径: 企业微信-工作台-管理企业-成员与部门管理-单击成员-账号的值",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "默认关闭自动登录，发送 /weworkippw_login 至MP应用可唤起一次登录操作。验证手机时发送 /weworkippw_code 123456。关闭智能助手或加 /noai 前缀时，仍可发送 #登录企业微信 或 #123456。",
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "若开启自动登录，Cookie失效后会自动循环登录流程。若未及时登录会导致MP应用聊天框被塞满二维码。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "默认开启CookieCloud，会优先从CC同步cookie使用，建议开启。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "覆盖模式: 开启后新IP会直接覆写到已填写的IP列表，关闭则把新IP添加到已有列表里。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "检测IP周期：获取动态公网IP的间隔，推荐几分钟检测一次，有新IP才会请求企业微信管理更改。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "微信通知代理地址记得改回官方地址https://qyapi.weixin.qq.com/并重启MP。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "具体介绍和其他问题在项目主页，推荐先看一次：https://github.com/suraxiuxiu/MoviePilot-Plugins",
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ], {
            "enabled": False,
            "cron": "",
            "overwrite": False,
            "use_cookiecloud": True,
            "onlyonce": False,
            "cookie_header": "",
            "wechatUrl": "",
            "qr_send_users":"",
            "schedule_login": False,
            "status_cron" : "0 * * * *"
        }

    def get_page(self) -> List[dict]:
        if not self._enabled:
            vaild_text = "插件未启用"
            color =  "#F0E68C"
        elif self._cookie_valid:
            vaild_text = "缓存有效"
            color =  "#32CD32"
        else:
            vaild_text = "缓存失效"
            color =  "#ff0000"
            
        base_content = [
                            {
                                "component": "div",
                                "props": {
                                    "style": {
                                        "textAlign": "center" 
                                    }
                                },
                                "content": [
                                    {
                                        "component": "div",
                                        "text": vaild_text,
                                        "props": {
                                            "style": {
                                                "fontSize": "22px",
                                                "fontWeight": "bold",
                                                "color": "#ffffff",
                                                "backgroundColor": color,
                                                "padding": "8px",
                                                "borderRadius": "5px",
                                                "display": "inline-block", 
                                                "textAlign": "center",
                                                "marginBottom": "40px"
                                            }
                                        }
                                    }
                                ]
                            },
                            {
                                "component": "VRow",
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {
                                            "cols": 12,
                                        },
                                        "content": [
                                            {
                                                "component": "VAlert",
                                                "props": {
                                                    "type": "info",
                                                    "variant": "tonal",
                                                    "text": "展示缓存状态。缓存失效后，在登录期间会展示登录二维码。",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            },
                            {
                                "component": "VRow",
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {
                                            "cols": 12,
                                        },
                                        "content": [
                                            {
                                                "component": "VAlert",
                                                "props": {
                                                    "type": "info",
                                                    "variant": "tonal",
                                                    "text": "登录二维码也会发送到企业微信MP应用上，点开图片后可长按识别登录，此处二维码做备用登录。",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            },
                            {
                                "component": "VRow",
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {
                                            "cols": 12,
                                        },
                                        "content": [
                                            {
                                                "component": "VAlert",
                                                "props": {
                                                    "type": "info",
                                                    "variant": "tonal",
                                                    "text": "二维码获取会有间隔，如果不显示二维码，关闭窗口等一会再进即可。",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
        img_src = "https://gitee.com/suraxiuxiu/image/raw/master/loading-M.gif"
        if self._cookie_valid or not self._enabled:
            qr_tip = ""
        elif os.path.exists(self.qr_path):
            qr_tip = "扫描二维码登录"
        else:
            qr_tip = "二维码被玛露希尔爆破了,等一会再来吧"
        
        if os.path.exists(self.qr_path) and self._enabled and not self._cookie_valid:
            with open(self.qr_path, 'rb') as image_file:
                image_data = image_file.read()
                base64_image = base64.b64encode(image_data).decode('utf-8')
                img_src = f"data:image/png;base64,{base64_image}"
        
        # 如果开启了内置登录，插入二维码的组件
        if not self._cookie_valid:
            base_content[1:1] = [ 
                                    {
                                        "component": "div",
                                        "text": qr_tip,
                                        "props": {
                                            "class": "text-center"
                                        }
                                    },
                                    {
                                        "component": "img",
                                        "props": {
                                            "src": img_src,
                                            "style": {
                                                "width": "auto",
                                                "height": "auto",
                                                "maxWidth": "100%",
                                                "maxHeight": "100%",
                                                "display": "block",
                                                "margin": "0 auto"
                                            }
                                        }
                                    }
                                ]
        return base_content

    def stop_service(self):
        """
        退出插件
        """
        try:
            self._service_active = False
            with self._login_lock:
                self._login_cancel_event.set()
                self._login_generation += 1
                self._clear_login_code_wait()
            if self._scheduler:
                try:
                    self._scheduler.remove_all_jobs()
                except Exception as err:
                    logger.warning(f"移除企业微信插件定时任务失败：{err}")
                if self._scheduler.running:
                    self._scheduler.shutdown(wait=False)
                self._scheduler = None
            if self._driver:
                self._close_driver()
            if os.path.exists(self.qr_path):
                os.remove(self.qr_path)
        except Exception as e:
            logger.error("退出插件失败：%s" % str(e))
