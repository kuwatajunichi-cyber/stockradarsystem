// CSS の順序（styles → theme → shell）を保つため、この順で読み込む。
import "./styles.css";
import "./chrome.js";
import "./shell.css";
import { boot } from "./live.js";

boot();
