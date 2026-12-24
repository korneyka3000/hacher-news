// Будит сервер бота и запускает утренний выпуск: POST /internal/digest.
//
// Cron в Cloudflare живёт в UTC и не знает о летнем времени, поэтому он срабатывает
// в 6 и 7 часов UTC, а нужный из двух часов выбирается здесь по местному времени.
// Второй сигнал в том же часе — страховка: сервер повторы переносит безопасно.

const hourFormat = (timeZone) =>
  new Intl.DateTimeFormat("en-GB", { timeZone, hour: "2-digit", hourCycle: "h23" });

export default {
  async scheduled(controller, env) {
    const hour = Number(hourFormat(env.TIME_ZONE).format(controller.scheduledTime));
    if (hour !== env.LOCAL_HOUR) return;

    const response = await fetch(env.DIGEST_URL, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.DIGEST_TRIGGER_SECRET}` },
    });
    const body = await response.text();
    // Исключение помечает запуск упавшим в журнале Cloudflare.
    if (!response.ok) throw new Error(`digest: HTTP ${response.status} ${body.slice(0, 200)}`);
    console.log(`digest: ${body}`);
  },
};
