/* 本地 JSON API。读取可以取消，写入不会因超时自动重发。 */
function requestLane() {
  let active;
  function cancel() {
    active?.abort();
    active = null;
  }
  function begin() {
    cancel();
    const controller = new AbortController();
    active = controller;
    return {
      options: { signal: controller.signal },
      // 某些环境会在取消前就读完响应，仍须检查请求身份。
      current: () => active === controller,
    };
  }
  return { begin, cancel };
}

async function readApiResponse(response) {
  let data;
  try {
    data = await response.json();
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Error(`HTTP ${response.status}，服务返回了无法解析的响应`);
  }
  if (!response.ok) {
    // 仅取错误说明，不回显校验输入、调用栈、HTML 或完整的请求体。
    const detail = Array.isArray(data?.detail)
      ? data.detail.map((x) => x?.msg).filter(Boolean).join("；")
      : data?.message || data?.detail;
    throw new Error(typeof detail === "string" && detail ? detail.slice(0, 400) : `HTTP ${response.status}`);
  }
  return data;
}

async function apiGet(url, { signal, timeoutMs = 60000 } = {}) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (signal?.aborted) cancel();
  else signal?.addEventListener("abort", cancel, { once: true });
  const timer = setTimeout(cancel, timeoutMs);
  try {
    return await readApiResponse(await fetch(url, { signal: controller.signal, cache: "no-store" }));
  } catch (error) {
    if (controller.signal.aborted && !signal?.aborted) throw new Error("读取超时，请检查本地服务后重试");
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
}

async function apiSend(url, method, body, { timeoutMs = 120000 } = {}) {
  // 同步/推送请求可能已经到达本地服务。超时只结束等待，不重复发送。
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, {
      method,
      signal: controller.signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return await readApiResponse(response);
  } catch (error) {
    if (controller.signal.aborted || error instanceof TypeError) {
      throw new Error("未收到确认，请先核对提交结果，避免重复操作");
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}
