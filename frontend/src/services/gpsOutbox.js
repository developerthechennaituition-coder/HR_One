const DATABASE_NAME = "hrms-wfh-gps";
const DATABASE_VERSION = 1;
const STORE_NAME = "samples";
const RETAIN_SYNCED_MS = 24 * 60 * 60 * 1000;

let databasePromise;

function openDatabase() {
  if (!("indexedDB" in globalThis)) {
    return Promise.reject(new Error("Persistent GPS storage is unavailable in this browser."));
  }
  if (!databasePromise) {
    databasePromise = new Promise((resolve, reject) => {
      const request = indexedDB.open(DATABASE_NAME, DATABASE_VERSION);
      request.onupgradeneeded = () => {
        const database = request.result;
        if (!database.objectStoreNames.contains(STORE_NAME)) {
          const store = database.createObjectStore(STORE_NAME, { keyPath: "id" });
          store.createIndex("owner_id", "owner_id");
          store.createIndex("captured_at", "captured_at");
        }
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error || new Error("Unable to open GPS storage."));
      request.onblocked = () => reject(new Error("GPS storage is blocked by another HRMS tab."));
    });
  }
  return databasePromise;
}

async function transact(mode, operation) {
  const database = await openDatabase();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE_NAME, mode);
    const store = transaction.objectStore(STORE_NAME);
    let result;
    try {
      result = operation(store);
    } catch (error) {
      reject(error);
      return;
    }
    transaction.oncomplete = () => resolve(result?.result);
    transaction.onerror = () => reject(transaction.error || new Error("GPS storage transaction failed."));
    transaction.onabort = () => reject(transaction.error || new Error("GPS storage transaction was aborted."));
  });
}

export async function saveGpsSample(sample) {
  const database = await openDatabase();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE_NAME, "readwrite");
    const store = transaction.objectStore(STORE_NAME);
    const request = store.get(sample.id);
    request.onsuccess = () => {
      if (!request.result) store.add(sample);
    };
    request.onerror = () => reject(request.error || new Error("Unable to check for duplicate GPS samples."));
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error || new Error("GPS storage transaction failed."));
  });
}

export async function readGpsSamples(ownerId, sessionId = null) {
  const database = await openDatabase();
  const rows = await new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE_NAME, "readonly");
    const request = transaction.objectStore(STORE_NAME).index("owner_id").getAll(ownerId);
    request.onsuccess = () => resolve(request.result || []);
    request.onerror = () => reject(request.error || new Error("Unable to read stored GPS samples."));
  });
  const now = Date.now();
  return rows
    .filter((row) => row.status !== "failed" &&
      (!sessionId || row.session_id === sessionId) &&
      (row.status === "synced" || !row.next_retry_at || Number(row.next_retry_at) <= now))
    .sort((left, right) => left.captured_at - right.captured_at);
}

export async function updateGpsSample(id, changes) {
  const database = await openDatabase();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE_NAME, "readwrite");
    const store = transaction.objectStore(STORE_NAME);
    const request = store.get(id);
    request.onsuccess = () => {
      if (!request.result) {
        reject(new Error("The stored GPS sample no longer exists."));
        return;
      }
      store.put({ ...request.result, ...changes });
    };
    request.onerror = () => reject(request.error || new Error("Unable to update GPS sample status."));
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error || new Error("GPS storage transaction failed."));
  });
}

export async function getGpsQueueSummary(ownerId) {
  const database = await openDatabase();
  const rows = await new Promise((resolve, reject) => {
    const transaction = database.transaction(STORE_NAME, "readonly");
    const request = transaction.objectStore(STORE_NAME).index("owner_id").getAll(ownerId);
    request.onsuccess = () => resolve(request.result || []);
    request.onerror = () => reject(request.error || new Error("Unable to read GPS synchronization status."));
  });
  const cutoff = Date.now() - RETAIN_SYNCED_MS;
  const expiredIds = rows
    .filter((row) => row.status === "synced" && row.synced_at < cutoff)
    .map((row) => row.id);
  if (expiredIds.length) {
    await transact("readwrite", (store) => expiredIds.forEach((id) => store.delete(id)));
  }
  const expired = new Set(expiredIds);
  return rows.filter((row) => !expired.has(row.id)).reduce((summary, row) => {
    if (row.status in summary) summary[row.status] += 1;
    return summary;
  }, { pending: 0, syncing: 0, synced: 0, failed: 0 });
}

export function createGpsEventId(sessionId, timestamp, latitude, longitude) {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  if (globalThis.crypto?.getRandomValues) {
    const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
  }
  return `gps-${String(sessionId).slice(0, 24)}-${Number(timestamp).toString(36)}-${Number(latitude).toString(36)}-${Number(longitude).toString(36)}`.slice(0, 100);
}
