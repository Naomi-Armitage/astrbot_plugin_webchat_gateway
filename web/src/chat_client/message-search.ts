import "./message-search.css";

const icons = {
  arrow: "M20 12H4m7-7-7 7 7 7",
  pins: "M3 5h17M3 10h9M3 15h6M3 20h5M15 10h5l-1 2v3l2 2v1h-7v-1l2-2v-3zM17.5 18v4",
  pin: "M7 3h10l-2 3v5l4 4v1H5v-1l4-4V6zM12 16v6",
  close: "M6 6l12 12M18 6 6 18",
  search: "M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0M16 16l5 5",
  text: "M5 4h14M5 9h14M5 14h10M5 19h7",
  link: "M10 13a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-2 2M14 11a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l2-2",
  video: "M3 5h13v14H3zM16 10l5-3v10l-5-3",
  audio: "M9 18V5l11-2v13M9 18a3 3 0 1 1-3-3h3M20 16a3 3 0 1 1-3-3h3",
};
export function searchIcon(name: keyof typeof icons): string {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[name]}"/></svg>`;
}

export function searchButton(className: string, label: string, icon?: keyof typeof icons) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = className;
  button.title = label;
  button.setAttribute("aria-label", label);
  if (icon) button.innerHTML = searchIcon(icon);
  return button;
}

const categories = { "": "全部", image: "图片", video: "视频", file: "文件", audio: "音频", link: "链接", text: "文字" };
const fileTypes = { file: "全部文件", document: "文档", archive: "压缩包", code: "代码", installer: "安装包", other: "其他" };

export interface SearchItem {
  id: number;
  title: string;
  photo?: string;
  kind: "image" | "file" | "video" | "audio" | "link" | "text";
  day: string;
  meta: string;
  jump: () => void;
}
interface SearchPage {
  items: SearchItem[];
  before?: number | null;
}
interface PinActions {
  toggle: (id: number) => void;
  has: (id: number) => boolean;
}

export function setPinButton(button: HTMLButtonElement, pinned: boolean): void {
  button.title = pinned ? "取消置顶" : "置顶";
  button.setAttribute("aria-label", button.title);
  button.setAttribute("aria-pressed", String(pinned));
}

function highlight(label: HTMLElement, title: string, term: string): void {
  const start = term ? title.toLowerCase().indexOf(term.toLowerCase()) : -1;
  if (start < 0) {
    label.textContent = title;
    return;
  }
  const match = document.createElement("mark");
  match.textContent = title.slice(start, start + term.length);
  const left = start > 26 ? "…" + title.slice(start - 18, start) : title.slice(0, start);
  label.append(left, match, title.slice(start + term.length));
}

function thumbnail(item: SearchItem): HTMLElement {
  if (item.photo) {
    const image = document.createElement("img");
    image.className = "thumb";
    image.alt = "";
    image.loading = "lazy";
    image.src = item.photo;
    return image;
  }
  const thumb = document.createElement("span");
  thumb.className = "thumb " + item.kind;
  if (item.kind === "file" || item.kind === "image") {
    thumb.textContent = (item.title.split(".").pop() || "FILE").slice(0, 4).toUpperCase();
  } else {
    thumb.innerHTML = searchIcon(item.kind);
  }
  return thumb;
}

export class MessageSearch {
  readonly lookup = document.createElement("div");
  private readonly input: HTMLInputElement;
  private readonly clear: HTMLButtonElement;
  private readonly box = document.createElement("section");
  private readonly kinds = document.createElement("div");
  private readonly results = document.createElement("section");
  private readonly more = document.createElement("button");
  private category = "";
  private subtype = "file";
  private offset = 0;
  private searchOffset = 0;
  private sequence = 0;
  private timer?: number;
  private lastDay = "";
  private count = 0;
  private before?: number | null;
  returning = false;

  constructor(
    private area: HTMLElement,
    private load: (term: string, type: string, before?: number) => Promise<SearchPage>,
    private onChange: () => void,
    private pins?: PinActions,
  ) {
    this.lookup.className = "lookup";
    this.lookup.innerHTML = `<div class="field">${searchIcon("search")}<input autocomplete="off" maxlength="512"><button class="icon" aria-label="清除搜索">${searchIcon("close")}</button></div><button class="cancel">取消</button>`;
    this.input = this.lookup.querySelector("input")!;
    this.input.placeholder = pins ? "搜索消息或文件名" : "搜索当前会话";
    this.input.setAttribute("aria-label", this.input.placeholder);
    this.clear = this.lookup.querySelector(".icon")!;
    this.box.hidden = this.lookup.hidden = true;
    this.box.className = "finder";
    this.results.className = "results";
    this.results.setAttribute("aria-live", "polite");
    const bar = document.createElement("div");
    bar.className = "bar categories";
    this.kinds.className = "bar kinds";
    this.tabs(bar, pins ? categories : { "": "全部", image: "图片", link: "链接", text: "文字" });
    if (pins) this.tabs(this.kinds, fileTypes);
    this.box.append(bar, this.kinds, this.results);
    area.before(this.box);
    this.input.oninput = () => this.refresh(160);
    this.clear.onclick = () => {
      this.input.value = "";
      this.refresh();
      this.input.focus();
    };
    this.lookup.querySelector<HTMLButtonElement>(".cancel")!.onclick = () => this.close();
    this.more.className = "search-more";
    this.more.onclick = () => void this.render(this.sequence, this.before ?? undefined);
  }

  get searching() { return !this.box.hidden; }
  get isDrop() { return !!this.pins; }

  private tabs(bar: HTMLElement, options: Record<string, string>): void {
    for (const [value, label] of Object.entries(options)) {
      const button = document.createElement("button");
      button.value = value;
      button.textContent = label;
      button.onclick = () => {
        if (bar === this.kinds) this.subtype = value;
        else {
          this.category = value;
          this.subtype = "file";
        }
        this.refresh();
        button.scrollIntoView({ block: "nearest", inline: "nearest" });
      };
      bar.append(button);
    }
  }

  open(restore = false): void {
    this.offset = this.area.scrollTop;
    this.returning = false;
    this.area.classList.add("find-hidden");
    this.box.hidden = this.lookup.hidden = false;
    this.onChange();
    if (restore) this.results.scrollTop = this.searchOffset;
    else this.reset();
    this.input.focus({ preventScroll: true });
  }

  close(returning = false): void {
    if (!this.searching && !this.returning) return;
    const wasSearching = this.searching;
    this.searchOffset = this.results.scrollTop;
    this.returning = returning;
    this.box.hidden = this.lookup.hidden = true;
    this.area.classList.remove("find-hidden");
    if (!returning) {
      window.clearTimeout(this.timer);
      this.sequence++;
      this.results.replaceChildren();
    }
    this.onChange();
    if (wasSearching) this.area.scrollTop = this.offset;
  }

  private reset(): void {
    this.input.value = this.category = "";
    this.subtype = "file";
    this.refresh();
    for (const bar of this.box.querySelectorAll(".bar")) bar.scrollLeft = 0;
  }

  refresh(delay = 0): void {
    if (!this.searching) return;
    this.kinds.hidden = this.category !== "file";
    this.clear.hidden = !this.input.value;
    for (const button of this.box.querySelectorAll<HTMLButtonElement>(".bar button")) {
      const selected = button.parentElement === this.kinds ? this.subtype : this.category;
      button.setAttribute("aria-pressed", String(button.value === selected));
    }
    window.clearTimeout(this.timer);
    const seq = ++this.sequence;
    this.timer = window.setTimeout(() => void this.render(seq), delay);
  }

  syncPins(): void {
    if (!this.pins) return;
    for (const button of this.results.querySelectorAll<HTMLButtonElement>(".star")) {
      setPinButton(button, this.pins.has(Number(button.value)));
    }
  }

  private async render(seq: number, before?: number): Promise<void> {
    const term = this.input.value.trim();
    const type = this.category === "file" ? this.subtype : this.category;
    this.more.disabled = true;
    this.results.setAttribute("aria-busy", "true");
    let page: SearchPage;
    try {
      page = await this.load(term, type, before);
    } catch (error) {
      if (seq !== this.sequence) return;
      this.results.textContent = "搜索失败：" + (error as Error).message;
      this.results.removeAttribute("aria-busy");
      this.more.textContent = "重试";
      this.before = null;
      this.more.disabled = false;
      this.results.append(this.more);
      return;
    }
    if (seq !== this.sequence) return;
    this.results.removeAttribute("aria-busy");
    this.more.remove();
    if (!before) {
      this.results.replaceChildren();
      this.count = 0;
      this.lastDay = "";
      if (term) this.results.append(document.createElement("h2"));
    }
    this.before = page.before;
    this.count += page.items.length;
    if (term) this.results.querySelector("h2")!.textContent = "搜索结果 · " + this.count + (page.before ? "+" : "");
    if (!this.count) {
      this.results.innerHTML = '<div class="no-results">没有匹配的消息<button>清除筛选</button></div>';
      this.results.querySelector("button")!.onclick = () => this.reset();
      return;
    }
    let list: HTMLElement = this.results;
    if (type === "image") {
      list = this.results.querySelector(".photos") ?? document.createElement("div");
      list.className = "photos";
      if (!list.parentNode) this.results.append(list);
    }
    for (const item of page.items) {
      if (!term && type !== "image" && item.day !== this.lastDay) {
        const heading = document.createElement("h2");
        heading.textContent = this.lastDay = item.day;
        list.append(heading);
      }
      const row = document.createElement("article");
      row.dataset.id = String(item.id);
      const entry = searchButton("entry", "定位到原消息");
      entry.setAttribute("aria-label", item.title.slice(0, 80));
      entry.append(thumbnail(item));
      if (type !== "image") {
        const info = document.createElement("span");
        info.className = "info";
        info.innerHTML = '<span class="label"></span><span class="meta"></span>';
        highlight(info.firstElementChild as HTMLElement, item.title, term);
        info.lastElementChild!.textContent = term && this.pins ? item.day + " · " + item.meta : item.meta;
        entry.append(info);
      }
      entry.onclick = () => {
        this.close(true);
        item.jump();
      };
      row.append(entry);
      if (this.pins) {
        const pin = searchButton("icon star", "置顶", "pin");
        pin.value = String(item.id);
        setPinButton(pin, this.pins.has(item.id));
        pin.onclick = () => this.pins!.toggle(item.id);
        row.append(pin);
      }
      list.append(row);
    }
    if (this.before) {
      this.more.disabled = false;
      this.more.textContent = "加载更多";
      this.results.append(this.more);
    }
    if (!before) this.results.scrollTop = 0;
  }
}

export function searchHeader(header: HTMLElement, leavePins: () => void) {
  const heading = document.createElement("div");
  heading.className = "section-name";
  const title = document.createElement("span");
  heading.append(title);
  const back = searchButton("back", "返回 Drop", "arrow");
  const open = searchButton("icon-only search-open", "搜索", "search");
  const restore = searchButton("search-return", "返回搜索结果", "arrow");
  restore.append("返回搜索结果");
  header.querySelector("h1")!.after(back, heading, restore);
  header.querySelector(".actions")!.prepend(open);
  back.onclick = leavePins;
  return (view: MessageSearch, label: string, pinCount = 0) => {
    title.textContent = pinCount ? pinCount + " 条置顶消息" : label;
    header.classList.toggle("is-drop", view.isDrop);
    header.classList.toggle("finding", view.searching);
    header.classList.toggle("view-pins", !!pinCount);
    open.title = view.isDrop ? "搜索 Drop" : "搜索当前会话";
    open.setAttribute("aria-label", open.title);
    back.hidden = !pinCount;
    restore.hidden = !!pinCount || !view.returning;
    if (view.lookup.parentNode !== header) heading.after(view.lookup);
    open.onclick = () => view.open();
    restore.onclick = () => view.open(true);
  };
}

const cancelJump = new WeakMap<HTMLElement, () => void>();

export function locateMessage(area: HTMLElement, target: HTMLElement): void {
  cancelJump.get(area)?.();
  area.querySelector(".located")?.classList.remove("located");
  const offset = target.getBoundingClientRect().top - area.getBoundingClientRect().top;
  const start = area.scrollTop;
  const end = Math.max(0, Math.min(area.scrollHeight - area.clientHeight, start + offset - (area.clientHeight - target.offsetHeight) / 2));
  const duration = matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : Math.min(400, 140 + Math.sqrt(Math.abs(end - start)) * 6);
  const begin = performance.now();
  let frame = requestAnimationFrame(tick);
  const cancel = () => {
    cancelAnimationFrame(frame);
    cancelJump.delete(area);
    area.removeEventListener("touchstart", cancel);
    area.removeEventListener("wheel", cancel);
  };
  cancelJump.set(area, cancel);
  area.addEventListener("touchstart", cancel, { passive: true });
  area.addEventListener("wheel", cancel, { passive: true });
  function tick(time: number) {
    const fraction = duration ? Math.min(1, Math.max(0, (time - begin) / duration)) : 1;
    area.scrollTop = start + (end - start) * (1 - (1 - fraction) ** 3);
    if (fraction < 1) frame = requestAnimationFrame(tick);
    else {
      cancel();
      target.classList.add("located");
      window.setTimeout(() => target.classList.remove("located"), 1250);
    }
  }
}
