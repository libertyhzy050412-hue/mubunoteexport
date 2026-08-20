import unittest

from mubu_exporter import BrowserController, is_app_route, is_document_route


class PageSelectionRegressionTests(unittest.TestCase):
    def test_home_and_app_route_detection(self):
        self.assertFalse(is_app_route("https://mubu.com/home"))
        self.assertTrue(is_app_route("https://mubu.com/app"))
        self.assertTrue(is_app_route("https://mubu.com/app/anything"))
        self.assertTrue(is_document_route("https://mubu.com/doc/d123"))
        self.assertFalse(is_document_route("https://mubu.com/home"))

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import Error as PlaywrightError
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise unittest.SkipTest("Playwright 未安装")
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except PlaywrightError:
            cls.playwright.stop()
            raise unittest.SkipTest("Playwright Chromium 未安装")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "browser"):
            cls.browser.close()
        if hasattr(cls, "playwright"):
            cls.playwright.stop()

    def test_login_check_uses_app_tab_after_home_tab(self):
        context = self.browser.new_context()
        home_page = context.new_page()
        app_page = context.new_page()
        home_page.set_content("<main>幕布 home 登录页</main>")
        app_page.set_content("<main>我的文档</main>")

        events = []
        controller = BrowserController(lambda event, payload: events.append((event, payload)))
        controller.context = context
        controller.page = home_page
        controller._check_login()

        login_events = [payload for event, payload in events if event == "login"]
        self.assertTrue(login_events)
        self.assertTrue(login_events[-1]["ok"])
        self.assertIs(controller.page, app_page)
        context.close()


if __name__ == "__main__":
    unittest.main()
