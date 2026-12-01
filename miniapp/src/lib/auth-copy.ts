/**
 * Every sentence the sign-in screens show, in one place.
 *
 * The Mini App's other copy lives beside the screen that uses it; these are
 * gathered because three components (the gate, the browser page and the
 * widget button) say related things and must not contradict each other.
 */
export const AUTH_FA = {
  checking: 'در حال بررسی ورود…',

  browserTitle: 'به گیک وی‌پی‌ان خوش آمدی',
  browserLead:
    'این صفحه بیرون از تلگرام باز شده. برای دیدن سرویس‌ها، کیف پول و خرید، با حساب تلگرامت وارد شو.',
  signInCta: 'ورود با تلگرام',
  widgetLoading: 'در حال آماده‌سازی دکمهٔ ورود…',
  widgetPopupHint:
    'با زدن دکمه، پنجرهٔ تلگرام باز می‌شود. اگر باز نشد، اجازهٔ پاپ‌آپ را برای این سایت بده و دوباره امتحان کن.',
  widgetUnavailable:
    'ورود از مرورگر روی این سرویس فعال نیست. از داخل ربات در تلگرام وارد شو.',
  widgetFailedToLoad:
    'دکمهٔ ورود تلگرام بارگیری نشد. اتصال اینترنت را بررسی کن یا از داخل ربات وارد شو.',
  openInTelegram: 'باز کردن ربات در تلگرام',
  signingIn: 'در حال ورود…',
  signInRejected:
    'ورود تأیید نشد یا این ورود قبلاً استفاده شده است. دوباره روی «ورود با تلگرام» بزن.',
  signInOffline: 'اتصال به اینترنت برقرار نیست. دوباره امتحان کن.',
  privacyNote:
    'ما فقط شناسه، نام و نام کاربری تلگرامت را از خود تلگرام می‌گیریم. رمز عبوری از تو خواسته نمی‌شود.',

  shopInBrowser:
    'این فروشگاه فقط از داخل ربات خودش در تلگرام باز می‌شود. لینک را از همان ربات باز کن.',

  telegramExpiredTitle: 'نشست مینی‌اپ تمام شده',
  telegramExpiredLead:
    'برای امنیت حسابت، ورود قبلی دیگر معتبر نیست. مینی‌اپ را ببند و دوباره از ربات باز کن.',
  closeAndReopen: 'بستن مینی‌اپ',

  signOut: 'خروج از حساب در این مرورگر',
  signedOutDone: 'از حساب خارج شدی.',
} as const
