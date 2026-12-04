import React from 'react';
import {
  Activity,
  AlertCircle,
  ArrowDown,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  Atom,
  Award,
  BarChart2,
  Battery,
  Bell,
  Binary,
  BookOpen,
  Bookmark,
  Braces,
  Brain,
  Calculator,
  Calendar,
  Camera,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Circle,
  CircleDot,
  Clipboard,
  Clock,
  Cloud,
  Code,
  Code2,
  Compass,
  Copy,
  Cpu,
  Database,
  Download,
  Eye,
  FileCode,
  FileText,
  Filter,
  Flame,
  FlaskConical,
  Folder,
  Gauge,
  Github,
  Globe,
  GraduationCap,
  Hash,
  Headphones,
  Heart,
  HelpCircle,
  Home,
  Image as ImageIcon,
  Info,
  Key,
  Layers,
  LayoutGrid,
  Lightbulb,
  LineChart,
  Link,
  List,
  Lock,
  Mail,
  Map,
  MapPin,
  Maximize2,
  MessageSquare,
  Mic,
  Minus,
  Monitor,
  Moon,
  Music,
  Paperclip,
  Pause,
  Pencil,
  Percent,
  PieChart,
  Pin,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Rocket,
  Save,
  Scale,
  Search,
  Send,
  Settings,
  Share2,
  Shield,
  ShieldCheck,
  Sigma,
  SlidersHorizontal,
  Smartphone,
  Sparkles,
  Square,
  Star,
  Sun,
  Table,
  Tag,
  Target,
  Terminal,
  ThumbsUp,
  Timer,
  Trash2,
  TrendingDown,
  TrendingUp,
  Triangle,
  Upload,
  User,
  Users,
  Video,
  Volume2,
  Wand2,
  Wifi,
  XCircle,
  Zap,
  type LucideIcon,
} from 'lucide-react';

export const LUCIDE_ICON_REGISTRY: Record<string, LucideIcon> = {
  house: Home,
  home: Home,
  search: Search,
  settings: Settings,
  user: User,
  users: Users,
  heart: Heart,
  star: Star,
  download: Download,
  upload: Upload,
  folder: Folder,
  'file-text': FileText,
  'file-code': FileCode,
  calendar: Calendar,
  clock: Clock,
  timer: Timer,
  music: Music,
  headphones: Headphones,
  camera: Camera,
  monitor: Monitor,
  smartphone: Smartphone,
  globe: Globe,
  terminal: Terminal,
  code: Code,
  'code-2': Code2,
  github: Github,
  bell: Bell,
  shield: Shield,
  'shield-check': ShieldCheck,
  database: Database,
  wifi: Wifi,
  cpu: Cpu,
  battery: Battery,
  cloud: Cloud,
  'map-pin': MapPin,
  map: Map,
  sparkles: Sparkles,
  'book-open': BookOpen,
  bookmark: Bookmark,
  calculator: Calculator,
  check: Check,
  'check-circle': CheckCircle2,
  'check-circle-2': CheckCircle2,
  'alert-circle': AlertCircle,
  info: Info,
  'x-circle': XCircle,
  'chevron-left': ChevronLeft,
  'chevron-right': ChevronRight,
  'chevron-down': ChevronDown,
  'arrow-left': ArrowLeft,
  'arrow-right': ArrowRight,
  'arrow-up': ArrowUp,
  'arrow-down': ArrowDown,
  compass: Compass,
  'flask-conical': FlaskConical,
  flame: Flame,
  gauge: Gauge,
  layers: Layers,
  'layout-grid': LayoutGrid,
  lightbulb: Lightbulb,
  link: Link,
  list: List,
  lock: Lock,
  mail: Mail,
  'message-square': MessageSquare,
  play: Play,
  pause: Pause,
  plus: Plus,
  minus: Minus,
  'refresh-cw': RefreshCw,
  send: Send,
  'sliders-horizontal': SlidersHorizontal,
  'trending-up': TrendingUp,
  'trending-down': TrendingDown,
  zap: Zap,
  award: Award,
  'bar-chart-2': BarChart2,
  'line-chart': LineChart,
  'pie-chart': PieChart,
  table: Table,
  target: Target,
  'thumbs-up': ThumbsUp,
  eye: Eye,
  filter: Filter,
  hash: Hash,
  image: ImageIcon,
  key: Key,
  'maximize-2': Maximize2,
  mic: Mic,
  paperclip: Paperclip,
  pencil: Pencil,
  percent: Percent,
  pin: Pin,
  radio: Radio,
  rocket: Rocket,
  save: Save,
  scale: Scale,
  'share-2': Share2,
  sun: Sun,
  moon: Moon,
  tag: Tag,
  'trash-2': Trash2,
  video: Video,
  'volume-2': Volume2,
  'wand-2': Wand2,
  activity: Activity,
  atom: Atom,
  binary: Binary,
  brain: Brain,
  braces: Braces,
  'circle-dot': CircleDot,
  clipboard: Clipboard,
  copy: Copy,
  'graduation-cap': GraduationCap,
  'help-circle': HelpCircle,
  sigma: Sigma,
  triangle: Triangle,
  square: Square,
  circle: Circle,
};

export function normalizeIconName(name?: string): string {
  if (!name) return 'sparkles';
  return name
    .trim()
    .replace(/([a-z0-9])([A-Z])/g, '$1-$2')
    .replace(/[_\s]+/g, '-')
    .toLowerCase();
}

export interface GenIconProps {
  name?: string;
  size?: number;
  strokeWidth?: number;
  className?: string;
}

export const GenIcon: React.FC<GenIconProps> = React.memo(
  ({ name, size = 20, strokeWidth = 1.75, className = '' }) => {
    const key = normalizeIconName(name);
    const IconComp = LUCIDE_ICON_REGISTRY[key] ?? CircleDot;
    return (
      <IconComp
        style={{ width: size, height: size }}
        strokeWidth={strokeWidth}
        className={`shrink-0 ${className}`}
        aria-hidden="true"
      />
    );
  }
);

GenIcon.displayName = 'GenIcon';

/**
 * Compact Lucide path kit injected into ChromelessWidgetFrame (genui-html escape hatch)
 * so custom HTML/Canvas widgets can call window.zhilingIcon(name, size) or <i data-icon="name"></i>.
 */
export const GENUI_IFRAME_ICON_SCRIPT = `
<script data-zhiling-icons="1">
(function(){
  var P = {
    house: '<path d="M15 21v-8a1 1 0 0 0-1-1h-4a1 1 0 0 0-1 1v8"/><path d="M3 10a2 2 0 0 1 .709-1.528l7-5.999a2 2 0 0 1 2.582 0l7 5.999A2 2 0 0 1 21 10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z"/>',
    user: '<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    clock: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    calendar: '<path d="M8 2v4"/><path d="M16 2v4"/><rect width="18" height="18" x="3" y="4" rx="2"/><path d="M3 10h18"/>',
    check: '<path d="M20 6 9 17l-5-5"/>',
    play: '<polygon points="6 3 20 12 6 21 6 3"/>',
    pause: '<rect x="14" y="4" width="4" height="16" rx="1"/><rect x="6" y="4" width="4" height="16" rx="1"/>',
    'refresh-cw': '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
    sparkles: '<path d="M9.937 15.5A2 2 0 0 0 8.5 14.063l-6.135-1.582a.5.5 0 0 1 0-.962L8.5 9.936A2 2 0 0 0 9.937 8.5l1.582-6.135a.5.5 0 0 1 .963 0L14.063 8.5A2 2 0 0 0 15.5 9.937l6.135 1.581a.5.5 0 0 1 0 .964L15.5 14.063a2 2 0 0 0-1.437 1.437l-1.582 6.135a.5.5 0 0 1-.963 0z"/>',
    download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" x2="12" y1="15" y2="3"/>',
    'chevron-down': '<path d="m6 9 6 6 6-6"/>',
    'chevron-right': '<path d="m9 18 6-6-6-6"/>',
    'trending-up': '<polyline points="22 7 13.5 15.5 8.5 10.5 2 17"/><polyline points="16 7 22 7 22 13"/>',
    cpu: '<rect width="16" height="16" x="4" y="4" rx="2"/><rect width="6" height="6" x="9" y="9" rx="1"/><path d="M15 2v2"/><path d="M15 20v2"/><path d="M2 15h2"/><path d="M2 9h2"/><path d="M20 15h2"/><path d="M20 9h2"/><path d="M9 2v2"/><path d="M9 20v2"/>',
    gauge: '<path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/>',
    lightbulb: '<path d="M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5"/><path d="M9 18h6"/><path d="M10 22h4"/>',
    info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>'
  };
  window.zhilingIcon = function(name, size){
    var s = size || 18;
    var key = String(name || 'sparkles').toLowerCase();
    var body = P[key] || '<circle cx="12" cy="12" r="5"/>';
    return '<svg xmlns="http://www.w3.org/2000/svg" width="'+s+'" height="'+s+'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' + body + '</svg>';
  };
  function hydrate(){
    var nodes = document.querySelectorAll('[data-icon]');
    for(var i=0;i<nodes.length;i++){
      var el = nodes[i];
      var name = el.getAttribute('data-icon');
      var sz = Number(el.getAttribute('data-size') || '18');
      el.innerHTML = window.zhilingIcon(name, sz);
    }
  }
  if(document.readyState==='loading'){ document.addEventListener('DOMContentLoaded', hydrate); } else { hydrate(); }
})();
</script>
`;
