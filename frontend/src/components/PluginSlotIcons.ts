import {
  faBolt,
  faChartLine,
  faClock,
  faFile,
  faFilm,
  faFolder,
  faGlobe,
  faList,
  faMagnifyingGlass,
  faPlug,
  faPuzzlePiece,
  faSliders,
  faTable,
  faTv,
  faWaveSquare,
  faWrench,
  type IconDefinition,
} from "@fortawesome/free-solid-svg-icons";

const hasOwn = Object.prototype.hasOwnProperty;

/** Fixed FontAwesome allowlist for plugin UI slot icons; never accepts raw SVG, HTML, or URLs. */
export const PLUGIN_SLOT_ICONS: Record<string, IconDefinition> = {
  puzzle: faPuzzlePiece,
  plug: faPlug,
  wrench: faWrench,
  sliders: faSliders,
  bolt: faBolt,
  clock: faClock,
  list: faList,
  table: faTable,
  chart: faChartLine,
  activity: faWaveSquare,
  file: faFile,
  folder: faFolder,
  search: faMagnifyingGlass,
  globe: faGlobe,
  film: faFilm,
  tv: faTv,
};

export function resolvePluginSlotIcon(name?: string): IconDefinition {
  if (typeof name !== "string") {
    return faPuzzlePiece;
  }
  const key = name.trim().toLowerCase();
  if (!key || !hasOwn.call(PLUGIN_SLOT_ICONS, key)) {
    return faPuzzlePiece;
  }
  return PLUGIN_SLOT_ICONS[key];
}
