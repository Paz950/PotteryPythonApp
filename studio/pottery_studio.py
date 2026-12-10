"""
Pottery Studio - full-process GUI for archaeological pottery schemes.
Plan and decisions: docs/studio_plan.md. All math lives in core/pottery_processor.py.
"""
import sys
import os
import numpy as np
import trimesh
from PyQt5.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QPushButton, QLabel, QFileDialog,
                             QTabWidget, QMessageBox, QRadioButton, QButtonGroup,
                             QCheckBox, QGroupBox, QTextEdit, QScrollArea,
                             QSpinBox, QDoubleSpinBox, QComboBox, QGridLayout, QListWidget)
from PyQt5.QtCore import Qt, QTimer
import pyvista as pv
from pyvistaqt import QtInteractor
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas, NavigationToolbar2QT
from matplotlib.figure import Figure
from matplotlib.widgets import LassoSelector
import matplotlib.patches as patches
from shapely.geometry import Point, LineString, Polygon
from matplotlib.collections import LineCollection, PolyCollection

# The shared calculations live in ../core (project layout: studio/, core/, legacy/, beta_amit/, docs/)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core"))
import pottery_processor

RIM_COLOR = '#d9534f'
BASE_COLOR = '#2e6fd8'
PICK_COLOR = '#f0ad4e'
CLAY_COLOR = '#d8c3a5'
SLICE_COLOR = '#4caf50'

# Rim / base circle fit: when to warn (warning only, the plane is still set)
FIT_RMS_WARN = 1.0     # mm – typical distance of the clicked points from the fitted circle
FIT_MAX_WARN = 2.0     # mm – the worst point's distance from the circle
ARC_WARN = 90.0        # degrees – points spanning a shorter arc give only an estimated diameter

# Section material (raster) – from the archaeologist's drawing guide (texture/M1, M2).
# Ceramic is solid black; the others are line patterns, drawn in vessel mm (same scale as the scale bar).
# angle: direction of the lines, counter-clockwise from horizontal (45 = '/', 135 = '\').
MATERIALS = {
    'ceramic': {'label': "Ceramic"},
    'stone':   {'label': "Stone",   'spacing': 0.5, 'width': 0.25, 'angle': 135},
    'faience': {'label': "Faience", 'spacing': 0.8, 'width': 0.4,  'angle': 90},
    'metal':   {'label': "Metal",   'spacing': 1.0, 'width': 0.4,  'angle': 45,  'cross': True},
    # dash / gap: dash length and the gap between dashes, as multiples of the spacing
    'bone':    {'label': "Bone",    'spacing': 1.6, 'width': 0.7,  'angle': 60,  'dash': 0.9, 'gap': 1.1},
}

# Surface treatments (slip / burnish) – drawn where the user's lasso overlaps the vessel surface.
# angle: direction on the surface where the lasso was drawn; surfaces of the other kind
# (outside <-> inside) get the mirrored direction. Slip: '\' outside, '/' inside (the guide).
# width: line width or dot size (pt). irregularity: 0 = regular, 1 = very uneven.
TREATMENTS = {
    'slip':          {'label': "Slip",              'spacing': 1.2, 'width': 0.4, 'angle': 135, 'irregularity': None},
    'burnish':       {'label': "Dense Burnish",     'spacing': 1.0, 'width': 0.5, 'angle': 0,   'irregularity': 0.5},
    'burnish_slip':  {'label': "Burnish over Slip", 'spacing': 1.0, 'width': 0.5, 'angle': 0,   'irregularity': 0.5},
    'white_slip':    {'label': "White Slip",        'spacing': 3.0, 'width': 2.0, 'angle': None, 'irregularity': 0.8},
}
# The slip layer under "Burnish over Slip": very dense thin diagonal lines (looks grey)
BOS_SLIP_SPACING = 0.4   # × the burnish spacing
BOS_SLIP_WIDTH = 0.15    # pt

STEP_NAMES = [
    "Step 1: Raw Points & Handle Selection",
    "Step 2: Profile Boundary (Concave Hull)",
    "Step 3: Outer / Inner Wall Splitting",
    "Step 4: Automatic Thickness Measurement",
    "Step 5: Inner Wall Offset & Base Floor Clip",
    "Step 6: Solid Polygon Assembly",
]


def _polygons(geom):
    """List of Polygons in a shapely geometry (Polygon / MultiPolygon / collection)."""
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == 'Polygon':
        return [geom]
    return [g for g in getattr(geom, 'geoms', []) if g.geom_type == 'Polygon']


class PotteryStudio(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Pottery Studio")
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(int(screen.width() * 0.8), int(screen.height() * 0.85))

        # Loaded data (raw STL coordinates)
        self.stl_file_path = ""
        self.mesh_raw = None          # pyvista PolyData
        self.mesh_faces = None        # Mx3 triangle indices (for cutting the mesh itself)
        self._section_mesh = None     # (key, trimesh) cache of the aligned mesh used for cutting
        self.points_raw = None        # Nx3
        self.rim_points_raw = None    # Nx3 (N >= 3), picked on the tip of the rim
        self.base_points_raw = None   # Nx3 (N >= 3), picked on the tip of the base
        self.rim_fit_info = None      # fit quality of the rim circle (pottery_processor.fit_circle_3d)
        self.base_fit_info = None

        # Alignment (derived from the chosen plane)
        self.align_R = None
        self.align_center = None
        self.aligned_points = None
        self.rim_circle = None        # (center, radius, normal) in aligned coordinates
        self.base_circle = None

        # UI state
        self.alignment_choice = None  # 'rim' / 'base' chosen by the user, None = default by vessel type
        self.axis_choice = None       # 'rim' / 'base' / 'centers' chosen by the user, None = default by vessel type
        self.picking_target = None    # 'rim' / 'base' while picking
        self.pick_buffer = []         # picked points (display coordinates)

        # Profile (right side)
        self.frame = None             # slicing frame (pottery_processor.slice_frame)
        self.axis_mode = None         # 'rim' / 'base' / 'centers' actually used
        self.profile_uv = None        # right-side slice points, uv coordinates
        self.solid_poly = None        # 6-step pipeline result (uv)
        self.diag = {}
        self.left_lines_uv = []       # left external view for non-symmetrical vessels (uv lines)
        self.dirty_views = set()      # tabs that need redrawing when shown

        # Handle (right side) and noise cleaning
        self.keep_mask = None         # bool per vertex; False = removed by "Lasso Clean Noise"
        self.handle_lasso_uv = None   # lasso polygon around the handle (uv of the handle angle)
        self.handle_outline_uv = None # external-view outline of the handle (uv Polygon)
        self.handle_angle = None      # profile angle at which the handle was lassoed (seen side-on)
        self.handle_frame = None      # slicing frame at the handle angle
        self.handle_mask3d = None     # bool per vertex: the handle's points (kept out of the section)
        self.handle_free = None       # nearest angle whose slice misses the handle
        self.handle_on_left = False   # "Add Handle to Left Side"
        self.section_line_uv = None   # section line drawn across the handle (uv, 2 points)
        self.handle_sec = None        # result of pottery_processor.handle_section
        self.interaction = None       # 'handle' / 'noise' / 'section' while the user draws
        self.selectors = {}           # active LassoSelectors per canvas
        self._line_start = None       # section / texture line being drawn (drawing coordinates)
        self._temp_line = None
        self.texture_lines_uv = []    # straight texture/decoration lines (uv, 2 points each)
        self._exporting = False       # True while saving: helper markings are not drawn
        # Section material (raster); each material keeps its own pattern settings
        self.material = 'ceramic'
        self.material_params = {k: {p: v for p, v in m.items() if p != 'label'} for k, m in MATERIALS.items()}
        # Surface treatment areas: dicts with type, lasso_uv, kind ('outside'/'inside'), spacing,
        # width, angle, irregularity, seed. Settings for the next lasso are kept per type.
        self.treatments = []
        self.treat_defaults = {k: {p: v for p, v in t.items() if p != 'label'} for k, t in TREATMENTS.items()}
        self.left_region_uv = None    # outside surface of the left half (non-symmetrical vessels)

        # Recompute the profile shortly after the last angle/ratio change (keeps the spinbox responsive)
        self.profile_timer = QTimer(self)
        self.profile_timer.setSingleShot(True)
        self.profile_timer.setInterval(120)
        self.profile_timer.timeout.connect(self.update_profile)
        # Same for the pattern settings (material and surface treatments): redraw the Scheme once
        self.scheme_timer = QTimer(self)
        self.scheme_timer.setSingleShot(True)
        self.scheme_timer.setInterval(150)
        self.scheme_timer.timeout.connect(self._redraw_scheme_now)

        self._apply_stylesheet()
        self._init_ui()
        self._update_controls()

    # ------------------------------------------------------------------ UI
    def _apply_stylesheet(self):
        # Light greens theme, consistent with main.py
        style = """
        QMainWindow {
            background-color: #eef7f0;
        }
        QWidget {
            font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, sans-serif;
            font-size: 10pt;
            color: #1a3320;
        }
        QScrollArea, QScrollArea > QWidget > QWidget {
            background-color: #eef7f0;
            border: none;
        }
        QPushButton {
            background-color: #ffffff;
            border: 2px solid #a3cfa9;
            border-radius: 6px;
            padding: 8px 12px;
            font-weight: 600;
            color: #2b5434;
        }
        QPushButton:hover {
            background-color: #e1f2e3;
            border-color: #7bc085;
        }
        QPushButton:pressed {
            background-color: #c0e6c5;
        }
        QPushButton:checked {
            background-color: #fff3d6;
            border-color: #f0ad4e;
            color: #7a4b00;
        }
        QPushButton:disabled {
            background-color: #f5fcf6;
            color: #b0c4b3;
            border: 2px solid #dbe8dd;
        }
        QGroupBox {
            background-color: #f7fbf8;
            border: 1px solid #c9decb;
            border-radius: 8px;
            margin-top: 14px;
            padding: 10px 8px 8px 8px;
            font-weight: bold;
            color: #2b5434;
        }
        QGroupBox::title {
            subcontrol-origin: margin;
            left: 10px;
            padding: 0 4px;
        }
        QGroupBox:disabled {
            color: #b0c4b3;
        }
        QRadioButton, QCheckBox {
            font-weight: 600;
            color: #2b5434;
            spacing: 6px;
            padding: 2px 0;
        }
        QRadioButton:disabled, QCheckBox:disabled {
            color: #b0c4b3;
        }
        QTabWidget::pane {
            border: 1px solid #c9decb;
            background: #ffffff;
            border-radius: 8px;
            margin-top: -1px;
        }
        QTabBar::tab {
            background: #f0f7f1;
            border: 1px solid #c9decb;
            padding: 0.4em 1.4em;
            border-top-left-radius: 6px;
            border-top-right-radius: 6px;
            color: #55755b;
        }
        QTabBar::tab:selected {
            background: #ffffff;
            border-bottom-color: #ffffff;
            color: #1a3320;
        }
        QTabBar::tab:hover:!selected {
            background: #e6f2e8;
        }
        QLabel {
            color: #2b5434;
        }
        QLabel#status {
            font-weight: normal;
            color: #55755b;
            padding-left: 4px;
        }
        QLabel#hint {
            font-weight: normal;
            font-style: italic;
            color: #6b8a70;
        }
        QTextEdit {
            background: #ffffff;
            border: none;
            font-family: Consolas, 'Courier New', monospace;
            font-size: 9pt;
        }
        QSpinBox, QDoubleSpinBox, QComboBox {
            background-color: #ffffff;
            border: 2px solid #a3cfa9;
            border-radius: 6px;
            padding: 3px 6px;
            font-weight: bold;
            color: #2b5434;
        }
        QSpinBox:disabled, QDoubleSpinBox:disabled {
            color: #b0c4b3;
            border-color: #dbe8dd;
        }
        QPushButton#small {
            padding: 4px 6px;
        }
        QLabel#stepInfo {
            font-weight: bold;
            background: #eaf6ec;
            padding: 4px 10px;
            border-radius: 4px;
        }
        """
        self.setStyleSheet(style)

    def _init_ui(self):
        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QHBoxLayout(main_widget)

        # ---------- Left control panel ----------
        panel_widget = QWidget()
        panel = QVBoxLayout(panel_widget)
        panel.setContentsMargins(4, 4, 8, 4)

        # 1. Load STL
        self.btn_load = QPushButton("Load STL")
        self.btn_load.clicked.connect(self.load_stl)
        panel.addWidget(self.btn_load)
        self.lbl_file = QLabel("No file loaded")
        self.lbl_file.setObjectName("status")
        self.lbl_file.setWordWrap(True)
        panel.addWidget(self.lbl_file)

        # 2. Vessel type + symmetry
        self.grp_type = QGroupBox("Vessel Type")
        type_layout = QVBoxLayout(self.grp_type)
        self.rb_sherd = QRadioButton("Sherd")
        self.rb_whole = QRadioButton("Whole Vessel")
        self.rb_sherd.setChecked(True)
        self.type_group = QButtonGroup(self)
        self.type_group.addButton(self.rb_sherd)
        self.type_group.addButton(self.rb_whole)
        self.type_group.buttonClicked.connect(self.on_vessel_type_changed)
        type_layout.addWidget(self.rb_sherd)
        type_layout.addWidget(self.rb_whole)
        self.chk_symmetrical = QCheckBox("Symmetrical")
        self.chk_symmetrical.setChecked(True)
        self.chk_symmetrical.toggled.connect(self.on_symmetry_changed)
        type_layout.addWidget(self.chk_symmetrical)
        # Checked: both walls were scanned -> use them as they are; unchecked: complete the inner wall
        self.chk_inner_scanned = QCheckBox("Inner Wall Fully Scanned")
        self.chk_inner_scanned.setChecked(True)   # default for a Sherd
        self.chk_inner_scanned.toggled.connect(self.on_inner_scanned_changed)
        type_layout.addWidget(self.chk_inner_scanned)
        panel.addWidget(self.grp_type)

        # 3. Rim / base planes
        self.grp_planes = QGroupBox("Planes")
        planes_layout = QVBoxLayout(self.grp_planes)
        self.btn_rim_plane = QPushButton("Set Rim Plane")
        self.btn_rim_plane.setCheckable(True)
        self.btn_rim_plane.clicked.connect(lambda: self.toggle_picking('rim'))
        planes_layout.addWidget(self.btn_rim_plane)
        self.lbl_rim = QLabel("Rim: not set")
        self.lbl_rim.setObjectName("status")
        self.lbl_rim.setWordWrap(True)
        planes_layout.addWidget(self.lbl_rim)
        self.btn_base_plane = QPushButton("Set Base Plane")
        self.btn_base_plane.setCheckable(True)
        self.btn_base_plane.clicked.connect(lambda: self.toggle_picking('base'))
        planes_layout.addWidget(self.btn_base_plane)
        self.lbl_base = QLabel("Base: not set")
        self.lbl_base.setObjectName("status")
        self.lbl_base.setWordWrap(True)
        planes_layout.addWidget(self.lbl_base)
        # Shown only while picking (shared by the rim and the base)
        pick_row = QHBoxLayout()
        self.btn_undo_point = QPushButton("Undo Last Point")
        self.btn_undo_point.setObjectName("small")
        self.btn_undo_point.clicked.connect(self.undo_last_point)
        pick_row.addWidget(self.btn_undo_point)
        self.btn_cancel_pick = QPushButton("Cancel")
        self.btn_cancel_pick.setObjectName("small")
        self.btn_cancel_pick.clicked.connect(self.cancel_picking)
        pick_row.addWidget(self.btn_cancel_pick)
        planes_layout.addLayout(pick_row)
        hint = QLabel("Click at least 3 points (5–8 recommended) spread along the tip of the rim / base, "
                      "then click Finish.")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        planes_layout.addWidget(hint)
        panel.addWidget(self.grp_planes)

        # 4. Alignment plane
        self.grp_align = QGroupBox("Alignment Plane")
        align_layout = QVBoxLayout(self.grp_align)
        self.rb_align_rim = QRadioButton("Rim")
        self.rb_align_base = QRadioButton("Base")
        self.align_group = QButtonGroup(self)
        self.align_group.addButton(self.rb_align_rim)
        self.align_group.addButton(self.rb_align_base)
        self.align_group.buttonClicked.connect(self.on_alignment_clicked)
        align_layout.addWidget(self.rb_align_rim)
        align_layout.addWidget(self.rb_align_base)
        self.lbl_align = QLabel("Not aligned")
        self.lbl_align.setObjectName("status")
        self.lbl_align.setWordWrap(True)
        align_layout.addWidget(self.lbl_align)
        panel.addWidget(self.grp_align)

        # Symmetry axis (the line the profile is sliced around and mirrored across)
        self.grp_axis = QGroupBox("Symmetry Axis")
        axis_layout = QVBoxLayout(self.grp_axis)
        self.rb_axis = {
            'rim': QRadioButton("Perpendicular to Rim"),
            'base': QRadioButton("Perpendicular to Base"),
            'centers': QRadioButton("Base Center → Rim Center"),
        }
        self.axis_group = QButtonGroup(self)
        for mode, rb in self.rb_axis.items():
            self.axis_group.addButton(rb)
            axis_layout.addWidget(rb)
        self.axis_group.buttonClicked.connect(self.on_axis_clicked)
        panel.addWidget(self.grp_axis)

        # 5. Profile (right side)
        self.grp_profile = QGroupBox("Profile")
        profile_layout = QVBoxLayout(self.grp_profile)
        angle_grid = QGridLayout()
        angle_grid.addWidget(QLabel("Angle:"), 0, 0)
        self.spin_angle = QSpinBox()
        self.spin_angle.setRange(0, 359)
        self.spin_angle.setWrapping(True)
        self.spin_angle.setSuffix("°")
        self.spin_angle.valueChanged.connect(self.schedule_profile_update)
        angle_grid.addWidget(self.spin_angle, 0, 1, 1, 3)
        for col, delta in enumerate((-5, -1, 1, 5)):
            text = f"◀ {delta}°" if delta < 0 else f"+{delta}° ▶"
            btn = QPushButton(text)
            btn.setObjectName("small")
            btn.clicked.connect(lambda _=False, d=delta: self.change_angle(d))
            angle_grid.addWidget(btn, 1, col)
        profile_layout.addLayout(angle_grid)
        ratio_row = QHBoxLayout()
        ratio_row.addWidget(QLabel("Hull Ratio:"))
        self.spin_ratio = QDoubleSpinBox()
        self.spin_ratio.setRange(0.01, 0.25)
        self.spin_ratio.setSingleStep(0.01)
        self.spin_ratio.setValue(0.03)
        self.spin_ratio.valueChanged.connect(self.schedule_profile_update)
        ratio_row.addWidget(self.spin_ratio)
        profile_layout.addLayout(ratio_row)
        self.lbl_profile = QLabel("Set a plane to see the profile.")
        self.lbl_profile.setObjectName("status")
        self.lbl_profile.setWordWrap(True)
        profile_layout.addWidget(self.lbl_profile)
        panel.addWidget(self.grp_profile)

        # Handle
        self.grp_handle = QGroupBox("Handle")
        handle_layout = QVBoxLayout(self.grp_handle)
        hint = QLabel("Rotate the angle until the handle is seen side-on, then lasso it. With \"Section at a "
                      "Nearby Angle\" the section moves to the nearest angle without the handle – you can "
                      "adjust it, but keep it close to the handle.")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        handle_layout.addWidget(hint)
        # Off (default): the section stays at the handle angle, without the handle's points.
        # On: the section moves to the nearest angle without the handle (two angles).
        self.chk_two_angles = QCheckBox("Section at a Nearby Angle (without the handle)")
        self.chk_two_angles.setChecked(False)
        self.chk_two_angles.toggled.connect(self.on_two_angles_changed)
        handle_layout.addWidget(self.chk_two_angles)
        self.btn_lasso_handle = QPushButton("Lasso Handle")
        self.btn_lasso_handle.setCheckable(True)
        self.btn_lasso_handle.clicked.connect(lambda: self.set_interaction('handle'))
        handle_layout.addWidget(self.btn_lasso_handle)
        self.btn_clear_handle = QPushButton("Clear Handle")
        self.btn_clear_handle.clicked.connect(self.clear_handle)
        handle_layout.addWidget(self.btn_clear_handle)
        self.btn_handle_left = QPushButton("Add Handle to Left Side")
        self.btn_handle_left.setCheckable(True)
        self.btn_handle_left.clicked.connect(self.toggle_handle_left)
        handle_layout.addWidget(self.btn_handle_left)
        self.btn_section = QPushButton("Draw Handle Section Line")
        self.btn_section.setCheckable(True)
        self.btn_section.clicked.connect(lambda: self.set_interaction('section'))
        handle_layout.addWidget(self.btn_section)
        self.lbl_handle = QLabel("")
        self.lbl_handle.setObjectName("status")
        self.lbl_handle.setWordWrap(True)
        handle_layout.addWidget(self.lbl_handle)
        panel.addWidget(self.grp_handle)


        # Clean noise
        self.grp_noise = QGroupBox("Clean Noise")
        noise_layout = QVBoxLayout(self.grp_noise)
        self.btn_lasso_noise = QPushButton("Lasso Clean Noise")
        self.btn_lasso_noise.setCheckable(True)
        self.btn_lasso_noise.clicked.connect(lambda: self.set_interaction('noise'))
        noise_layout.addWidget(self.btn_lasso_noise)
        self.btn_restore = QPushButton("Restore Removed Points")
        self.btn_restore.clicked.connect(self.restore_points)
        noise_layout.addWidget(self.btn_restore)
        panel.addWidget(self.grp_noise)

        # Texture & raster: texture lines, section material (and, in stage 2, surface treatments).
        # Everything here is drawn on the Scheme tab only.
        self.grp_texture = QGroupBox("Texture && Raster")
        texture_layout = QVBoxLayout(self.grp_texture)
        self.btn_texture = QPushButton("Add Texture Lines")
        self.btn_texture.setCheckable(True)
        self.btn_texture.clicked.connect(lambda: self.set_interaction('texture'))
        texture_layout.addWidget(self.btn_texture)
        self.btn_undo_texture = QPushButton("Undo Last Line")
        self.btn_undo_texture.clicked.connect(self.undo_texture_line)
        texture_layout.addWidget(self.btn_undo_texture)

        mat_grid = QGridLayout()
        mat_grid.addWidget(QLabel("Section Material:"), 0, 0)
        self.combo_material = QComboBox()
        for key, m in MATERIALS.items():
            self.combo_material.addItem(m['label'], key)
        self.combo_material.currentIndexChanged.connect(self.on_material_changed)
        mat_grid.addWidget(self.combo_material, 0, 1)
        mat_grid.addWidget(QLabel("Spacing:"), 1, 0)
        self.spin_mat_spacing = QDoubleSpinBox()
        self.spin_mat_spacing.setRange(0.2, 20.0)
        self.spin_mat_spacing.setSingleStep(0.1)
        self.spin_mat_spacing.setSuffix(" mm")
        mat_grid.addWidget(self.spin_mat_spacing, 1, 1)
        mat_grid.addWidget(QLabel("Line Width:"), 2, 0)
        self.spin_mat_width = QDoubleSpinBox()
        self.spin_mat_width.setRange(0.05, 3.0)
        self.spin_mat_width.setSingleStep(0.05)
        self.spin_mat_width.setSuffix(" pt")
        mat_grid.addWidget(self.spin_mat_width, 2, 1)
        mat_grid.addWidget(QLabel("Direction:"), 3, 0)
        self.spin_mat_angle = QSpinBox()
        self.spin_mat_angle.setRange(0, 179)
        self.spin_mat_angle.setWrapping(True)
        self.spin_mat_angle.setSuffix("°")
        mat_grid.addWidget(self.spin_mat_angle, 3, 1)
        texture_layout.addLayout(mat_grid)
        dir_row = QHBoxLayout()
        self.mat_dir_buttons = []
        # '\' = going down from left to right, '/' = going down from right to left
        for text, angle in (("\\", 135), ("/", 45), ("—", 0), ("|", 90)):
            btn = QPushButton(text)
            btn.setObjectName("small")
            btn.setToolTip(f"{angle}°")
            btn.clicked.connect(lambda _=False, a=angle: self.spin_mat_angle.setValue(a))
            dir_row.addWidget(btn)
            self.mat_dir_buttons.append(btn)
        texture_layout.addLayout(dir_row)
        for spin in (self.spin_mat_spacing, self.spin_mat_width, self.spin_mat_angle):
            spin.valueChanged.connect(self.on_material_param_changed)

        # Surface treatment (slip / burnish) areas, lassoed on the Scheme
        tr_grid = QGridLayout()
        tr_grid.addWidget(QLabel("Surface Treatment:"), 0, 0)
        self.combo_treat = QComboBox()
        for key, t in TREATMENTS.items():
            self.combo_treat.addItem(t['label'], key)
        self.combo_treat.currentIndexChanged.connect(self.on_treat_type_changed)
        tr_grid.addWidget(self.combo_treat, 0, 1)
        texture_layout.addLayout(tr_grid)
        self.btn_lasso_treat = QPushButton("Lasso Treatment Area")
        self.btn_lasso_treat.setCheckable(True)
        self.btn_lasso_treat.clicked.connect(lambda: self.set_interaction('treatment'))
        texture_layout.addWidget(self.btn_lasso_treat)
        tr_params = QGridLayout()
        tr_params.addWidget(QLabel("Spacing:"), 0, 0)
        self.spin_tr_spacing = QDoubleSpinBox()
        self.spin_tr_spacing.setRange(0.3, 20.0)
        self.spin_tr_spacing.setSingleStep(0.1)
        self.spin_tr_spacing.setSuffix(" mm")
        tr_params.addWidget(self.spin_tr_spacing, 0, 1)
        self.lbl_tr_width = QLabel("Line Width:")
        tr_params.addWidget(self.lbl_tr_width, 1, 0)
        self.spin_tr_width = QDoubleSpinBox()
        self.spin_tr_width.setRange(0.05, 6.0)
        self.spin_tr_width.setSingleStep(0.05)
        self.spin_tr_width.setSuffix(" pt")
        tr_params.addWidget(self.spin_tr_width, 1, 1)
        tr_params.addWidget(QLabel("Direction:"), 2, 0)
        self.spin_tr_angle = QSpinBox()
        self.spin_tr_angle.setRange(0, 179)
        self.spin_tr_angle.setWrapping(True)
        self.spin_tr_angle.setSuffix("°")
        tr_params.addWidget(self.spin_tr_angle, 2, 1)
        tr_params.addWidget(QLabel("Irregularity:"), 3, 0)
        self.spin_tr_irr = QDoubleSpinBox()
        self.spin_tr_irr.setRange(0.0, 1.0)
        self.spin_tr_irr.setSingleStep(0.1)
        tr_params.addWidget(self.spin_tr_irr, 3, 1)
        texture_layout.addLayout(tr_params)
        tr_dir_row = QHBoxLayout()
        self.tr_dir_buttons = []
        for text, angle in (("\\", 135), ("/", 45), ("—", 0), ("|", 90)):
            btn = QPushButton(text)
            btn.setObjectName("small")
            btn.setToolTip(f"{angle}°")
            btn.clicked.connect(lambda _=False, a=angle: self.spin_tr_angle.setValue(a))
            tr_dir_row.addWidget(btn)
            self.tr_dir_buttons.append(btn)
        texture_layout.addLayout(tr_dir_row)
        for spin in (self.spin_tr_spacing, self.spin_tr_width, self.spin_tr_angle, self.spin_tr_irr):
            spin.valueChanged.connect(self.on_treat_param_changed)
        self.btn_new_pattern = QPushButton("New Pattern")
        self.btn_new_pattern.setToolTip("A new random version of the selected area's pattern")
        self.btn_new_pattern.clicked.connect(self.new_treat_pattern)
        texture_layout.addWidget(self.btn_new_pattern)
        self.list_treat = QListWidget()
        self.list_treat.setMaximumHeight(self.fontMetrics().height() * 6)
        self.list_treat.currentRowChanged.connect(self.on_treat_selected)
        # Clicking the selected area again deselects it
        self._treat_row_changed = False
        self.list_treat.itemClicked.connect(self.on_treat_clicked)
        texture_layout.addWidget(self.list_treat)
        self.btn_delete_treat = QPushButton("Delete Area")
        self.btn_delete_treat.clicked.connect(self.delete_treatment)
        texture_layout.addWidget(self.btn_delete_treat)
        self.lbl_treat = QLabel("")
        self.lbl_treat.setObjectName("status")
        self.lbl_treat.setWordWrap(True)
        texture_layout.addWidget(self.lbl_treat)
        panel.addWidget(self.grp_texture)

        # Saving the scheme
        self.grp_finish = QGroupBox("Save")
        finish_layout = QVBoxLayout(self.grp_finish)
        self.btn_save = QPushButton("Save Scheme Image")
        self.btn_save.clicked.connect(self.save_scheme_image)
        finish_layout.addWidget(self.btn_save)
        panel.addWidget(self.grp_finish)

        panel.addStretch()

        scroll = QScrollArea()
        scroll.setWidget(panel_widget)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # Width from the content, so labels are never cut (fonts scale with Windows display settings)
        scroll.setMinimumWidth(panel_widget.sizeHint().width() + scroll.verticalScrollBar().sizeHint().width() + 6)

        # ---------- Right view area ----------
        self.tabs = QTabWidget()
        # Bold via the font (not the stylesheet) so Qt sizes the tabs for bold text
        tab_font = self.tabs.tabBar().font()
        tab_font.setBold(True)
        self.tabs.tabBar().setFont(tab_font)

        self.view_3d_widget = QWidget()
        v3d_layout = QVBoxLayout(self.view_3d_widget)
        self.plotter = QtInteractor(self.view_3d_widget)
        self.plotter.set_background('white')
        v3d_layout.addWidget(self.plotter.interactor)
        self.tabs.addTab(self.view_3d_widget, "3D View")

        # Scheme (final drawing, live preview)
        self.fig_scheme, self.canvas_scheme, tab = self._make_canvas_tab()
        self.ax_scheme = self.fig_scheme.add_subplot(111)
        self.tabs.addTab(tab, "Scheme")

        # Step Inspector (one pipeline step, large)
        self.tab_step = QWidget()
        step_layout = QVBoxLayout(self.tab_step)
        step_ctrl = QHBoxLayout()
        btn_prev = QPushButton("◀ Previous Step")
        btn_prev.clicked.connect(lambda: self.combo_step.setCurrentIndex(max(self.combo_step.currentIndex() - 1, 0)))
        step_ctrl.addWidget(btn_prev)
        self.combo_step = QComboBox()
        self.combo_step.addItems(STEP_NAMES)
        self.combo_step.currentIndexChanged.connect(self.render_selected_step)
        step_ctrl.addWidget(self.combo_step, stretch=1)
        btn_next = QPushButton("Next Step ▶")
        btn_next.clicked.connect(lambda: self.combo_step.setCurrentIndex(
            min(self.combo_step.currentIndex() + 1, self.combo_step.count() - 1)))
        step_ctrl.addWidget(btn_next)
        step_layout.addLayout(step_ctrl)
        self.lbl_step_info = QLabel("")
        self.lbl_step_info.setObjectName("stepInfo")
        step_layout.addWidget(self.lbl_step_info)
        self.fig_step = self._make_figure()
        self.canvas_step = FigureCanvas(self.fig_step)
        step_layout.addWidget(NavigationToolbar2QT(self.canvas_step, self.tab_step))
        step_layout.addWidget(self.canvas_step, stretch=1)
        self.ax_step = self.fig_step.add_subplot(111)
        self.tabs.addTab(self.tab_step, "Step Inspector")

        # All 6 steps side by side
        self.fig_grid, self.canvas_grid, tab = self._make_canvas_tab()
        self.tabs.addTab(tab, "All Steps Grid")

        self.tabs.currentChanged.connect(self._render_dirty_views)
        # Drawing the handle section line on the scheme
        self.canvas_scheme.mpl_connect('button_press_event', self.on_scheme_press)
        self.canvas_scheme.mpl_connect('motion_notify_event', self.on_scheme_motion)
        self.canvas_scheme.mpl_connect('button_release_event', self.on_scheme_release)

        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.tabs.addTab(self.txt_log, "Log")

        main_layout.addWidget(scroll, 1)
        main_layout.addWidget(self.tabs, 4)

    def _make_figure(self):
        """Figure whose DPI follows the screen's text scaling, so chart text matches the UI text size."""
        dpi = QApplication.primaryScreen().logicalDotsPerInch() * 0.9
        return Figure(facecolor='white', dpi=dpi)

    def _make_canvas_tab(self):
        """A tab with a matplotlib canvas and its navigation toolbar (zoom/pan)."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        fig = self._make_figure()
        canvas = FigureCanvas(fig)
        layout.addWidget(NavigationToolbar2QT(canvas, tab))
        layout.addWidget(canvas, stretch=1)
        return fig, canvas, tab

    def log(self, msg):
        self.txt_log.append(msg)
        try:
            print(msg)
        except UnicodeEncodeError:
            # The console's code page (e.g. Hebrew cp1255) lacks symbols such as Ø or ⚠
            enc = getattr(sys.stdout, 'encoding', None) or 'ascii'
            print(msg.encode(enc, errors='replace').decode(enc, errors='replace'))

    # ------------------------------------------------------------------ State helpers
    def vessel_type(self):
        return 'whole' if self.rb_whole.isChecked() else 'sherd'

    def plane_points_raw(self, plane):
        return self.rim_points_raw if plane == 'rim' else self.base_points_raw

    def effective_alignment_plane(self):
        """The plane used for alignment: the user's choice or the vessel-type default,
        falling back to the other plane if the preferred one is not set."""
        preferred = self.alignment_choice or ('base' if self.vessel_type() == 'whole' else 'rim')
        other = 'rim' if preferred == 'base' else 'base'
        if self.plane_points_raw(preferred) is not None:
            return preferred
        if self.plane_points_raw(other) is not None:
            return other
        return None

    def to_display(self, pts_raw):
        """Raw STL coordinates -> current display coordinates (aligned if available)."""
        if self.align_R is None:
            return np.asarray(pts_raw, dtype=float)
        return pottery_processor.apply_alignment(pts_raw, self.align_R, self.align_center)

    def to_raw(self, pts_display):
        """Current display coordinates -> raw STL coordinates."""
        pts = np.asarray(pts_display, dtype=float)
        if self.align_R is None:
            return pts
        return np.dot(pts - self.align_center, self.align_R) + self.align_center

    # ------------------------------------------------------------------ Load
    def load_stl(self, file_path=None):
        if not file_path or not isinstance(file_path, str):
            file_path, _ = QFileDialog.getOpenFileName(self, "Open STL", "", "STL Files (*.stl)")
        if not file_path:
            return
        self._stop_picking()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            mesh = trimesh.load(file_path)
            if isinstance(mesh, trimesh.Scene):
                mesh = mesh.dump(concatenate=True)
            self.mesh_raw = pv.wrap(mesh)
            self.points_raw = np.asarray(mesh.vertices, dtype=float)
            self.mesh_faces = np.asarray(mesh.faces)
            self._section_mesh = None
        except Exception as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Load STL", f"Failed to load the STL file:\n{e}")
            return
        QApplication.restoreOverrideCursor()

        self.stl_file_path = file_path
        self.rim_points_raw = None
        self.base_points_raw = None
        self.keep_mask = np.ones(len(self.points_raw), dtype=bool)
        self._reset_handle()
        self._reset_texture()
        self.alignment_choice = None
        self.lbl_file.setText(os.path.basename(file_path))
        self.log(f"Loaded {file_path}: {len(self.points_raw):,} vertices, "
                 f"size {np.ptp(self.points_raw, axis=0).round(1)} mm")
        self.update_alignment(reset_camera=True)

    # ------------------------------------------------------------------ Vessel type
    def on_vessel_type_changed(self, _button=None):
        # Changing the vessel type restores its default alignment plane and symmetry axis
        self.alignment_choice = None
        self.axis_choice = None
        # Default: a sherd is scanned on both walls, a whole vessel usually only outside
        self.chk_inner_scanned.blockSignals(True)
        self.chk_inner_scanned.setChecked(self.vessel_type() == 'sherd')
        self.chk_inner_scanned.blockSignals(False)
        self.log(f"Vessel type: {'Whole Vessel' if self.vessel_type() == 'whole' else 'Sherd'}")
        if self.points_raw is not None:
            self.update_alignment(reset_camera=True)
        else:
            self._update_controls()

    def on_symmetry_changed(self, checked):
        self.log(f"Symmetrical: {'yes' if checked else 'no'}")
        self._update_handle_controls()
        if self.frame is not None:
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                self.update_left_side()
            finally:
                QApplication.restoreOverrideCursor()
            self.dirty_views.add('scheme')
            self._render_dirty_views()

    def on_inner_scanned_changed(self, checked):
        self.log(f"Inner wall fully scanned: {'yes – scanned walls are used' if checked else 'no – inner wall is completed'}")
        if self.aligned_points is not None:
            self.update_profile()

    def on_alignment_clicked(self, button):
        self.alignment_choice = 'rim' if button is self.rb_align_rim else 'base'
        self.update_alignment(reset_camera=True)

    def on_axis_clicked(self, button):
        self.axis_choice = next(mode for mode, rb in self.rb_axis.items() if rb is button)
        self.log(f"Symmetry axis: {button.text()}")
        self._reset_handle(reason="the symmetry axis changed")
        self._reset_texture(reason="the symmetry axis changed")
        self.update_profile()

    # ------------------------------------------------------------------ Picking
    def toggle_picking(self, target):
        """Set Rim/Base Plane starts picking (any earlier points of that plane are replaced);
        while picking, the same button reads "Finish … Plane" and sets the plane."""
        if self.picking_target == target:
            self.finish_picking()
            return
        self._stop_picking()
        self.picking_target = target
        self.pick_buffer = []
        self.tabs.setCurrentIndex(0)
        self._update_controls()
        self.redraw_3d()
        try:
            self.plotter.enable_surface_point_picking(
                callback=self._on_point_picked, left_clicking=True,
                show_message=False, show_point=False)
        except Exception as e:
            self._stop_picking()
            QMessageBox.critical(self, "Picking", f"Could not start point picking:\n{e}")

    def _stop_picking(self):
        self.picking_target = None
        self.pick_buffer = []
        try:
            self.plotter.disable_picking()
        except Exception:
            pass
        self._update_controls()

    def _on_point_picked(self, point, *args):
        if self.picking_target is None or point is None:
            return
        try:
            self.pick_buffer.append(np.array(point, dtype=float))
            n = len(self.pick_buffer)
            color = RIM_COLOR if self.picking_target == 'rim' else BASE_COLOR
            self.plotter.add_mesh(pv.Sphere(radius=self._marker_size(), center=point),
                                  color=color, name=f'pick_{n}', pickable=False)
            self._show_pick_message()
            self._update_controls()
        except Exception as e:
            self._stop_picking()
            QMessageBox.critical(self, "Picking", f"Picking error:\n{e}")

    def undo_last_point(self):
        if self.picking_target is None or not self.pick_buffer:
            return
        self.plotter.remove_actor(f'pick_{len(self.pick_buffer)}')
        self.pick_buffer.pop()
        self._show_pick_message()
        self._update_controls()
        self.plotter.render()

    def cancel_picking(self):
        if self.picking_target is None:
            return
        target = self.picking_target
        self._stop_picking()
        self.log(f"{target.capitalize()} picking cancelled.")
        self.redraw_3d()

    def finish_picking(self):
        """Fits the circle to the picked points and sets the plane. If the points cannot
        define a circle (fewer than 3, or all on one line), picking continues."""
        target = self.picking_target
        if target is None or len(self.pick_buffer) < 3:
            return
        pts_raw = self.to_raw(np.array(self.pick_buffer))
        try:
            pottery_processor.fit_circle_3d(pts_raw)
        except ValueError:
            QMessageBox.warning(self, "Set Plane",
                                "The points are on one line. Please add points spread along the tip, "
                                "or undo the last points.")
            return
        self._stop_picking()
        self.set_plane(target, pts_raw)

    def set_plane(self, target, pts_raw):
        """Stores the picked points (raw coordinates, 3 or more) for the rim or base plane."""
        pts_raw = np.array(pts_raw, dtype=float)
        if target == 'rim':
            self.rim_points_raw = pts_raw
        else:
            self.base_points_raw = pts_raw
        coords = "; ".join(f"({p[0]:.3f}, {p[1]:.3f}, {p[2]:.3f})" for p in pts_raw)
        self.log(f"{target.capitalize()} plane set from {len(pts_raw)} points (STL coordinates): {coords}")
        self.update_alignment(reset_camera=True)
        info = self.plane_fit_info(target)
        if info is not None:
            circle = self.rim_circle if target == 'rim' else self.base_circle
            per_point = ", ".join(f"{e:.2f}" for e in info['errors'])
            self.log(f"{target.capitalize()} circle: Ø {circle[1] * 2 / 10:.2f} cm, "
                     f"fit error {info['rms_error']:.2f} mm (worst {info['max_error']:.2f} mm, "
                     f"point {info['worst_index'] + 1}), arc {info['arc_deg']:.0f}°; "
                     f"distance of each point from the circle (mm): {per_point}")
            for w in self.fit_warnings(info):
                self.log(f"⚠ {target.capitalize()}: {w}")

    def plane_fit_info(self, plane):
        return self.rim_fit_info if plane == 'rim' else self.base_fit_info

    @staticmethod
    def fit_warnings(info):
        """Warnings about a poor rim/base circle fit (the plane is set anyway)."""
        warnings = []
        if info is None:
            return warnings
        if info['n_points'] > 3 and (info['rms_error'] > FIT_RMS_WARN or info['max_error'] > FIT_MAX_WARN):
            warnings.append(f"Poor fit – point {info['worst_index'] + 1} is {info['max_error']:.1f} mm off the "
                            f"circle (marked in the 3D view). Re-pick the plane if it was a wrong click.")
        if info['arc_deg'] < ARC_WARN:
            warnings.append(f"Short arc ({info['arc_deg']:.0f}°) – the diameter is only an estimate. "
                            f"Spread the points along more of the tip if possible.")
        return warnings

    def _show_pick_message(self):
        name = "RIM" if self.picking_target == 'rim' else "BASE"
        n = len(self.pick_buffer)
        more = f"at least {3 - n} more" if n < 3 else "add more or click Finish"
        self.plotter.add_text(f"Click points on the tip of the {name}: {n} picked ({more})",
                              position='upper_left', font_size=12, color='black', name='pick_msg')

    def _marker_size(self):
        if self.points_raw is None:
            return 1.0
        return max(float(np.ptp(self.points_raw, axis=0).max()) * 0.008, 0.5)

    # ------------------------------------------------------------------ Alignment
    def update_alignment(self, reset_camera=False):
        """Recomputes the alignment from the effective plane and redraws everything."""
        # The handle lasso and section line are stored relative to the old slicing frame
        self._reset_handle(reason="the planes or the alignment changed")
        self._reset_texture(reason="the planes or the alignment changed")
        plane = self.effective_alignment_plane()
        self.align_R = self.align_center = None
        self.aligned_points = None
        self.rim_circle = self.base_circle = None
        self.rim_fit_info = self.base_fit_info = None

        if plane is not None and self.points_raw is not None:
            try:
                R, c = pottery_processor.alignment_from_points(
                    self.plane_points_raw(plane), points=self.points_raw, plane=plane)
                self.align_R, self.align_center = R, c
                self.aligned_points = pottery_processor.apply_alignment(self.points_raw, R, c)
            except Exception as e:
                QMessageBox.critical(self, "Alignment", f"Alignment failed:\n{e}")

        if self.points_raw is not None:
            try:
                # Circles fitted to all picked points: (center, radius, normal) + fit quality
                if self.rim_points_raw is not None:
                    *self.rim_circle, self.rim_fit_info = pottery_processor.fit_circle_3d(
                        self.to_display(self.rim_points_raw))
                    self.rim_circle = tuple(self.rim_circle)
                if self.base_points_raw is not None:
                    *self.base_circle, self.base_fit_info = pottery_processor.fit_circle_3d(
                        self.to_display(self.base_points_raw))
                    self.base_circle = tuple(self.base_circle)
            except Exception as e:
                QMessageBox.warning(self, "Planes", f"Could not compute a plane circle:\n{e}")

        self._update_controls()
        self._update_info()
        self.update_profile(redraw_3d=False)
        self.redraw_3d(reset_camera=reset_camera)

    def _update_info(self):
        for name, circle, info, label in (('Rim', self.rim_circle, self.rim_fit_info, self.lbl_rim),
                                          ('Base', self.base_circle, self.base_fit_info, self.lbl_base)):
            if circle is None or info is None:
                label.setText(f"{name}: not set")
                continue
            lines = [f"{name}: ✓  Ø {circle[1] * 2 / 10:.1f} cm · {info['n_points']} points"]
            if info['n_points'] > 3:
                lines.append(f"Fit error {info['rms_error']:.1f} mm · arc {info['arc_deg']:.0f}°")
            else:
                lines.append(f"Arc {info['arc_deg']:.0f}° · add more points to check the fit")
            lines += [f"⚠ {w}" for w in self.fit_warnings(info)]
            label.setText("\n".join(lines))

        plane = self.effective_alignment_plane()
        if self.aligned_points is None or plane is None:
            self.lbl_align.setText("Not aligned – set a plane first.")
            return
        lines = [f"Aligned to the {plane} plane.",
                 f"Height: {np.ptp(self.aligned_points[:, 2]) / 10:.1f} cm"]
        if self.rim_circle is not None and self.base_circle is not None:
            tilt = np.degrees(np.arccos(np.clip(abs(np.dot(self.rim_circle[2], self.base_circle[2])), 0, 1)))
            lines.append(f"Rim ↔ base tilt: {tilt:.1f}°")
        self.lbl_align.setText("\n".join(lines))

    # ------------------------------------------------------------------ Controls
    def _update_controls(self):
        loaded = self.points_raw is not None
        picking = self.picking_target is not None

        self.btn_load.setEnabled(not picking)
        self.grp_type.setEnabled(loaded and not picking)

        # While picking, the plane's button finishes it (enabled from 3 points); the other plane waits
        n = len(self.pick_buffer)
        for target, btn in (('rim', self.btn_rim_plane), ('base', self.btn_base_plane)):
            name = target.capitalize()
            if self.picking_target == target:
                btn.setEnabled(n >= 3)
                btn.setChecked(True)
                btn.setText(f"Finish {name} Plane ({n} points)")
            else:
                btn.setEnabled(loaded and not picking)
                btn.setChecked(False)
                btn.setText(f"Set {name} Plane")
        self.btn_undo_point.setVisible(picking)
        self.btn_cancel_pick.setVisible(picking)
        self.btn_undo_point.setEnabled(n > 0)

        # Only planes that are set can be used for alignment
        self.grp_align.setEnabled(loaded and not picking)
        self.rb_align_rim.setEnabled(self.rim_points_raw is not None)
        self.rb_align_base.setEnabled(self.base_points_raw is not None)
        plane = self.effective_alignment_plane() if loaded else None
        self.align_group.setExclusive(False)
        self.rb_align_rim.setChecked(plane == 'rim')
        self.rb_align_base.setChecked(plane == 'base')
        self.align_group.setExclusive(True)

        self.grp_profile.setEnabled(self.aligned_points is not None and not picking)

        # Axis modes need their planes; the effective mode is shown checked
        available = self._available_axis_modes()
        self.grp_axis.setEnabled(self.aligned_points is not None and not picking)
        effective = self.effective_axis_mode()
        self.axis_group.setExclusive(False)
        for mode, rb in self.rb_axis.items():
            rb.setEnabled(mode in available)
            rb.setChecked(mode == effective)
        self.axis_group.setExclusive(True)

        self._update_handle_controls()

    def _update_handle_controls(self):
        has_profile = self.frame is not None and self.picking_target is None
        has_handle = self.handle_outline_uv is not None
        self.grp_handle.setEnabled(has_profile)
        self.grp_noise.setEnabled(has_profile)
        self.btn_lasso_handle.setChecked(self.interaction == 'handle')
        self.btn_lasso_noise.setChecked(self.interaction == 'noise')
        self.btn_section.setChecked(self.interaction == 'section')
        self.btn_clear_handle.setEnabled(self.handle_lasso_uv is not None)
        self.btn_handle_left.setEnabled(has_handle and self.chk_symmetrical.isChecked())
        self.btn_handle_left.setChecked(self.handle_on_left and self.btn_handle_left.isEnabled())
        self.btn_handle_left.setText("Remove Handle from Left Side" if self.btn_handle_left.isChecked()
                                     else "Add Handle to Left Side")
        self.btn_section.setEnabled(has_handle)
        removed = 0 if self.keep_mask is None else int(np.sum(~self.keep_mask))
        self.btn_restore.setEnabled(removed > 0)
        self.btn_restore.setText(f"Restore Removed Points ({removed:,})" if removed else "Restore Removed Points")
        self.grp_finish.setEnabled(has_profile)
        self.grp_texture.setEnabled(has_profile)
        self.btn_texture.setChecked(self.interaction == 'texture')
        self.btn_undo_texture.setEnabled(bool(self.texture_lines_uv))
        self._update_material_controls()
        self._update_treat_controls()

    # ------------------------------------------------------------------ Section material (raster)
    def _update_material_controls(self):
        """Shows the current material's settings; ceramic (solid black) has none."""
        params = self.material_params[self.material]
        patterned = self.material != 'ceramic'
        for spin, key in ((self.spin_mat_spacing, 'spacing'), (self.spin_mat_width, 'width'),
                          (self.spin_mat_angle, 'angle')):
            spin.blockSignals(True)
            if patterned:
                spin.setValue(params[key])
            spin.setEnabled(patterned)
            spin.blockSignals(False)
        for btn in self.mat_dir_buttons:
            btn.setEnabled(patterned)

    def on_material_changed(self, _index=None):
        self.material = self.combo_material.currentData()
        self.log(f"Section material: {MATERIALS[self.material]['label']}")
        self._update_material_controls()
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    def on_material_param_changed(self, *_):
        if self.material == 'ceramic':
            return
        params = self.material_params[self.material]
        params['spacing'] = self.spin_mat_spacing.value()
        params['width'] = self.spin_mat_width.value()
        params['angle'] = self.spin_mat_angle.value()
        self.scheme_timer.start()

    def _redraw_scheme_now(self):
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    def _fill_section(self, ax, poly_d):
        """Fills a section (drawing coordinates) with the chosen material: solid black for ceramic,
        else white with the material's line pattern and a black outline."""
        for poly in _polygons(poly_d):
            # The section's extent counts for the view limits (the fills below do not)
            minx, miny, maxx, maxy = poly.bounds
            ax.plot([minx, maxx], [miny, maxy], visible=False)
            if self.material == 'ceramic':
                self._fill_rings(ax, [poly.exterior], 'black')
                self._fill_rings(ax, poly.interiors, 'white')
                continue
            p = self.material_params[self.material]
            # White first: covers what is behind the section (e.g. the handle roots)
            self._fill_rings(ax, [poly.exterior], 'white')
            angles = [p['angle'], p['angle'] + 90] if p.get('cross') else [p['angle']]
            # Dashes scale with the spacing, so the Spacing control changes the whole pattern's density
            dash = p['dash'] * p['spacing'] if p.get('dash') else None
            gap = p['gap'] * p['spacing'] if p.get('gap') else None
            segs = []
            for a in angles:
                segs += pottery_processor.hatch_segments(poly, p['spacing'], a, dash=dash, gap=gap)
            if segs:
                ax.add_collection(LineCollection(segs, colors='black', linewidths=p['width'], capstyle='butt'), autolim=False)
            for ring in [poly.exterior, *poly.interiors]:
                ax.plot(*ring.xy, 'k-', lw=1.0)

    @staticmethod
    def _fill_rings(ax, rings, color):
        """Filled rings as one PolyCollection – much faster than ax.fill for scanned outlines with
        thousands of points (ax.fill measures every point for the view limits)."""
        verts = [np.asarray(r.coords) for r in rings]
        if verts:
            ax.add_collection(PolyCollection(verts, facecolors=color, edgecolors='none', linewidths=0),
                              autolim=False)

    # ------------------------------------------------------------------ Surface treatments
    # The controls show the selected area's settings (changes apply to it at once); with no area
    # selected they are the settings for the next lasso of the chosen type.
    def _selected_treatment(self):
        row = self.list_treat.currentRow()
        return self.treatments[row] if 0 <= row < len(self.treatments) else None

    @staticmethod
    def _treat_text(t):
        side = "outside" if t['kind'] == 'outside' else "inside"
        return f"{TREATMENTS[t['type']]['label']} · {side} · {t['spacing']:.1f} mm"

    def _refresh_treat_list(self, select=-1):
        self.list_treat.blockSignals(True)
        self.list_treat.clear()
        for t in self.treatments:
            self.list_treat.addItem(self._treat_text(t))
        self.list_treat.setCurrentRow(select)
        self.list_treat.blockSignals(False)
        self._treat_row_changed = False
        self._update_treat_controls()

    def _update_treat_controls(self):
        sel = self._selected_treatment()
        ttype = sel['type'] if sel is not None else self.combo_treat.currentData()
        params = sel if sel is not None else self.treat_defaults[ttype]
        has_angle = TREATMENTS[ttype]['angle'] is not None
        has_irr = TREATMENTS[ttype]['irregularity'] is not None
        for spin, key, enabled in ((self.spin_tr_spacing, 'spacing', True), (self.spin_tr_width, 'width', True),
                                   (self.spin_tr_angle, 'angle', has_angle),
                                   (self.spin_tr_irr, 'irregularity', has_irr)):
            spin.blockSignals(True)
            if params.get(key) is not None:
                spin.setValue(params[key])
            spin.setEnabled(enabled)
            spin.blockSignals(False)
        for btn in self.tr_dir_buttons:
            btn.setEnabled(has_angle)
        self.lbl_tr_width.setText("Dot Size:" if ttype == 'white_slip' else "Line Width:")
        self.btn_lasso_treat.setChecked(self.interaction == 'treatment')
        self.btn_new_pattern.setEnabled(sel is not None and has_irr)
        self.btn_delete_treat.setEnabled(sel is not None)

    def on_treat_type_changed(self, _index=None):
        # Choosing a type prepares the next area: the selection is cleared
        self._refresh_treat_list(-1)
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    def on_treat_clicked(self, _item):
        # Qt reports a click after the selection change: a click that did not change the
        # selection was on the area that was already selected -> deselect it
        if self._treat_row_changed:
            self._treat_row_changed = False
            return
        self.list_treat.setCurrentRow(-1)
        self._treat_row_changed = False

    def on_treat_selected(self, row):
        self._treat_row_changed = row >= 0
        sel = self._selected_treatment()
        if sel is not None:
            self.combo_treat.blockSignals(True)
            self.combo_treat.setCurrentIndex(self.combo_treat.findData(sel['type']))
            self.combo_treat.blockSignals(False)
        self._update_treat_controls()
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    def on_treat_param_changed(self, *_):
        sel = self._selected_treatment()
        target = sel if sel is not None else self.treat_defaults[self.combo_treat.currentData()]
        target['spacing'] = self.spin_tr_spacing.value()
        target['width'] = self.spin_tr_width.value()
        if self.spin_tr_angle.isEnabled():
            target['angle'] = self.spin_tr_angle.value()
        if self.spin_tr_irr.isEnabled():
            target['irregularity'] = self.spin_tr_irr.value()
        if sel is not None:
            self.list_treat.item(self.list_treat.currentRow()).setText(self._treat_text(sel))
            self.scheme_timer.start()

    def new_treat_pattern(self):
        sel = self._selected_treatment()
        if sel is not None:
            sel['seed'] = int(np.random.default_rng().integers(0, 2 ** 31))
            self.dirty_views.add('scheme')
            self._render_dirty_views()

    def delete_treatment(self):
        row = self.list_treat.currentRow()
        if 0 <= row < len(self.treatments):
            t = self.treatments.pop(row)
            self.log(f"Surface treatment deleted: {self._treat_text(t)}")
        self._refresh_treat_list(-1)
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    def add_treatment(self, lasso_uv):
        """New area from a lasso on the Scheme. Its kind (outside/inside) is the side of the axis
        where most of the lasso lies; surfaces of the other kind inside it get the mirrored direction."""
        ttype = self.combo_treat.currentData()
        lasso_uv = np.asarray(lasso_uv, dtype=float)
        kind = 'outside' if Polygon(lasso_uv).centroid.x < 0 else 'inside'
        t = dict(self.treat_defaults[ttype], type=ttype, lasso_uv=lasso_uv, kind=kind,
                 seed=int(np.random.default_rng().integers(0, 2 ** 31)))
        if t['angle'] is not None and kind == 'inside':
            t['angle'] = (180 - t['angle']) % 180     # defaults are for the outside ('\' -> '/')
        lasso = pottery_processor.make_valid(Polygon(lasso_uv))
        if not any(not region.intersection(lasso).is_empty for region, _ in self._surface_regions()):
            self.lbl_treat.setText("⚠ The lasso does not cover the vessel – nothing was added.")
            return
        self.treatments.append(t)
        self.lbl_treat.setText("")
        self.log(f"Surface treatment added: {self._treat_text(t)}")
        self._refresh_treat_list(len(self.treatments) - 1)
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    def _surface_regions(self):
        """Where surface textures may be drawn (uv): list of (geometry, 'outside' / 'inside').
        Outside: the left half's external view and the handle(s). Inside: the right half between
        the axis and the section's inner wall. Both are kept below the rim line (handles are not).
        Cached while the geometry it is built from stays the same (see _regions_key)."""
        key = self._regions_key()
        cache = getattr(self, '_regions_cache', None)
        if cache is not None and self._same_key(cache[0], key):
            return cache[1]
        regions = self._compute_surface_regions()
        self._regions_cache = (key, regions)
        return regions

    def _regions_key(self):
        """The objects the surface regions depend on. The key holds references to them, so a
        match by identity ('is') always means the very same geometry."""
        return (self.frame, self.solid_poly, self.handle_outline_uv, self.left_region_uv,
                self.rim_circle, self.chk_symmetrical.isChecked(), self.handle_on_left)

    @staticmethod
    def _same_key(a, b):
        return len(a) == len(b) and all(x is y for x, y in zip(a, b))

    def _compute_surface_regions(self):
        regions = []
        if self.frame is None:
            return regions
        polys = _polygons(self.solid_poly)
        make_valid = pottery_processor.make_valid
        rim_left, rim_right = self.rim_points_uv()
        rim_v = pottery_processor.rim_line_v(rim_left, rim_right)
        try:
            # Outer wall of the right half (uv, bottom -> top)
            outer = None
            if polys:
                outer = self.diag.get('outer_coords')
                if outer is None or self.diag.get('skipped_steps'):
                    outer = pottery_processor.outer_wall_coords(max(polys, key=lambda p: p.area))
            if outer is not None and len(outer) >= 2:
                top_axis = rim_v(0.0) if rim_v is not None else outer[-1][1]
                span = np.ptp(outer[:, 0]) + np.ptp(outer[:, 1]) + 50.0
                v_min = outer[:, 1].min() - span
                clip_below = pottery_processor.below_rim_clip(rim_v, -span, span, v_min) if rim_v is not None else None

                def clip(geom, side):
                    half = Polygon([(0, v_min), (side * span, v_min), (side * span, v_min + 3 * span),
                                    (0, v_min + 3 * span)])
                    geom = make_valid(geom).intersection(half)
                    return geom.intersection(clip_below) if clip_below is not None else geom

                # Inside: the right half's silhouette minus the section (and the handle)
                silhouette = Polygon([(0.0, outer[0][1]), *map(tuple, outer), (0.0, top_axis)])
                inside = clip(silhouette, +1)
                for p in polys:
                    inside = inside.difference(p)
                if self.handle_outline_uv is not None:
                    inside = inside.difference(self.handle_outline_uv)
                if not inside.is_empty:
                    regions.append((inside, 'inside'))
                # Outside, symmetrical: the mirrored outer wall closed at the axis
                if self.chk_symmetrical.isChecked():
                    mirrored = pottery_processor.mirror_uv(outer)
                    left = clip(Polygon([(0.0, outer[0][1]), *map(tuple, mirrored), (0.0, top_axis)]), -1)
                    if not left.is_empty:
                        regions.append((left, 'outside'))
            if not self.chk_symmetrical.isChecked() and self.left_region_uv is not None:
                regions.append((self.left_region_uv, 'outside'))
            if self.handle_outline_uv is not None:
                regions.append((self.handle_outline_uv, 'outside'))
                if self.handle_on_left and self.chk_symmetrical.isChecked():
                    regions.append((pottery_processor.mirror_uv(self.handle_outline_uv), 'outside'))
        except Exception as e:
            self.log(f"Surface regions error: {e}")
        return regions

    def _draw_treatments(self, ax, fr):
        """Draws every treatment area: its lasso clipped to the vessel surface, with its pattern."""
        if not self.treatments:
            return
        regions = self._surface_regions()
        key = self._regions_key()
        make_valid = pottery_processor.make_valid
        for t in self.treatments:
            # The lasso clipped to the vessel surface (drawing coordinates), cached per area
            cached = t.get('_areas')
            if cached is None or not self._same_key(cached[0], key):
                lasso = make_valid(Polygon(t['lasso_uv']))
                areas = []
                for region, kind in regions:
                    area = region.intersection(lasso)
                    if not area.is_empty:
                        areas.append((pottery_processor.geometry_uv_to_drawing(area, fr), kind))
                t['_areas'] = cached = (key, areas)
            for area_d, kind in cached[1]:
                angle = t['angle']
                if angle is not None and kind != t['kind']:
                    angle = (180 - angle) % 180
                ttype = t['type']
                if ttype in ('slip', 'burnish_slip'):
                    if ttype == 'slip':
                        sp, w, a = t['spacing'], t['width'], angle
                    else:   # the slip layer: very dense thin diagonals, direction by side
                        sp, w = t['spacing'] * BOS_SLIP_SPACING, BOS_SLIP_WIDTH
                        a = 135 if kind == 'outside' else 45
                    segs = pottery_processor.hatch_segments(area_d, sp, a)
                    if segs:
                        ax.add_collection(LineCollection(segs, colors='black', linewidths=w, capstyle='butt'), autolim=False)
                if ttype in ('burnish', 'burnish_slip'):
                    segs, wf = pottery_processor.burnish_segments(area_d, t['spacing'], angle,
                                                                  t['irregularity'], seed=t['seed'])
                    if segs:
                        ax.add_collection(LineCollection(segs, colors='black', linewidths=t['width'] * wf,
                                                         capstyle='round'), autolim=False)
                if ttype == 'white_slip':
                    pts = pottery_processor.surface_dots(area_d, t['spacing'], t['irregularity'], seed=t['seed'])
                    if len(pts):
                        ax.scatter(pts[:, 0], pts[:, 1], s=t['width'] ** 2, c='black', marker='o', linewidths=0)
        # The selected area's lasso (helper marking, never saved) – only while the lasso tool is on
        sel = self._selected_treatment()
        if sel is not None and not self._exporting and self.interaction == 'treatment':
            d = pottery_processor.uv_to_drawing(np.vstack([sel['lasso_uv'], sel['lasso_uv'][:1]]), fr)
            ax.plot(d[:, 0], d[:, 1], '--', color=PICK_COLOR, lw=1)

    # ------------------------------------------------------------------ 3D view
    def redraw_3d(self, reset_camera=False):
        # clear_actors() keeps the lights (plotter.clear() removes them -> flat, unshaded model)
        self.plotter.clear_actors()
        if self.mesh_raw is None:
            self.plotter.render()
            return

        mesh = self.mesh_raw.copy()
        if self.align_R is not None:
            mesh.points = self.to_display(self.mesh_raw.points)
        self.plotter.add_mesh(mesh, color=CLAY_COLOR, smooth_shading=True, name='vessel')

        r = self._marker_size()
        for plane_pts, circle, color, name in ((self.rim_points_raw, self.rim_circle, RIM_COLOR, 'rim'),
                                               (self.base_points_raw, self.base_circle, BASE_COLOR, 'base')):
            if plane_pts is None:
                continue
            for i, p in enumerate(self.to_display(plane_pts)):
                self.plotter.add_mesh(pv.Sphere(radius=r, center=p), color=color,
                                      name=f'{name}_pt{i}', pickable=False)
            if circle is not None:
                self.plotter.add_mesh(self._circle_polyline(*circle), color=color, line_width=3,
                                      name=f'{name}_circle', pickable=False)
                self.plotter.add_mesh(pv.Sphere(radius=r * 0.8, center=circle[0]), color=color,
                                      name=f'{name}_center', pickable=False)
                # Poor fit: a translucent orange halo around the point farthest from the circle
                info = self.plane_fit_info(name)
                if info is not None and info['n_points'] > 3 and (
                        info['rms_error'] > FIT_RMS_WARN or info['max_error'] > FIT_MAX_WARN):
                    worst = self.to_display(plane_pts)[info['worst_index']]
                    self.plotter.add_mesh(pv.Sphere(radius=r * 2.2, center=worst), color=PICK_COLOR,
                                          opacity=0.45, name=f'{name}_worst', pickable=False)

        self._draw_slice_3d()

        # Points picked so far (display coordinates)
        if self.picking_target is not None:
            color = RIM_COLOR if self.picking_target == 'rim' else BASE_COLOR
            for i, p in enumerate(self.pick_buffer):
                self.plotter.add_mesh(pv.Sphere(radius=r, center=p), color=color,
                                      name=f'pick_{i + 1}', pickable=False)
            self._show_pick_message()

        self.plotter.add_axes()
        if reset_camera:
            if self.align_R is not None:
                self.plotter.view_xz()   # side view: the alignment plane is horizontal
            else:
                self.plotter.reset_camera()
        self.plotter.render()

    def _draw_slice_3d(self):
        """Symmetry axis and the right-side slicing half-plane (updated on every angle change)."""
        for name in ('slice_plane', 'axis_line'):
            self.plotter.remove_actor(name)
        if self.frame is None or self.aligned_points is None:
            return
        fr = self.frame
        v = np.dot(self.aligned_points - fr['origin'], fr['a'])
        v0, v1 = v.min() - 5, v.max() + 5
        u1 = (self.profile_uv[:, 0].max() if self.profile_uv is not None and len(self.profile_uv) else 50) + 15
        corners = pottery_processor.uv_to_3d([[0, v0], [u1, v0], [u1, v1], [0, v1]], fr)
        quad = pv.PolyData(corners, faces=[4, 0, 1, 2, 3])
        self.plotter.add_mesh(quad, color=SLICE_COLOR, opacity=0.25, name='slice_plane', pickable=False)
        axis_pts = pottery_processor.uv_to_3d([[0, v0], [0, v1]], fr)
        self.plotter.add_mesh(pv.Line(axis_pts[0], axis_pts[1]), color='black', line_width=3,
                              name='axis_line', pickable=False)

    @staticmethod
    def _circle_polyline(center, radius, normal, n=120):
        normal = np.asarray(normal, dtype=float)
        ref = np.array([1.0, 0.0, 0.0]) if abs(normal[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
        b1 = np.cross(normal, ref)
        b1 /= np.linalg.norm(b1)
        b2 = np.cross(normal, b1)
        t = np.linspace(0, 2 * np.pi, n)
        pts = center + radius * (np.outer(np.cos(t), b1) + np.outer(np.sin(t), b2))
        return pv.lines_from_points(pts)

    # ------------------------------------------------------------------ Profile
    def change_angle(self, delta):
        self.spin_angle.setValue((self.spin_angle.value() + delta) % 360)

    def schedule_profile_update(self, *args):
        self.profile_timer.start()

    def _available_axis_modes(self):
        modes = set()
        if self.rim_points_raw is not None:
            modes.add('rim')
        if self.base_points_raw is not None:
            modes.add('base')
        if self.rim_points_raw is not None and self.base_points_raw is not None:
            modes.add('centers')
        return modes

    def effective_axis_mode(self):
        """The user's axis choice, or the default by vessel type (Sherd -> perpendicular to rim,
        Whole -> perpendicular to base), falling back to the plane that is set."""
        available = self._available_axis_modes()
        if self.axis_choice in available:
            return self.axis_choice
        preferred = 'base' if self.vessel_type() == 'whole' else 'rim'
        if preferred in available:
            return preferred
        other = 'rim' if preferred == 'base' else 'base'
        return other if other in available else None

    def update_profile(self, redraw_3d=True):
        """Slices the aligned cloud at the current angle and runs the 6-step pipeline."""
        self.frame = None
        self.profile_uv = None
        self.solid_poly = None
        self.diag = {}
        self.axis_mode = self.effective_axis_mode() if self.aligned_points is not None else None
        # The hull ratio is only used when the inner wall is completed
        self.spin_ratio.setEnabled(not self.chk_inner_scanned.isChecked())

        if self.axis_mode is not None:
            try:
                axis_pt, axis_dir = pottery_processor.build_symmetry_axis(
                    self.axis_mode, self.rim_circle, self.base_circle)
                self.frame = pottery_processor.slice_frame(axis_pt, axis_dir, self.spin_angle.value())
                # The handle's own points never enter the cross-section (the section is taken
                # at an angle without the handle; the handle is drawn from its own angle)
                self.profile_uv = pottery_processor.extract_axis_profile(
                    self.active_points(exclude_handle=True), self.frame)
                if self.chk_inner_scanned.isChecked():
                    # Inner wall fully scanned: the section is painted from the mesh cut itself
                    self.solid_poly, self.diag, err = pottery_processor.run_scanned_profile(
                        self.section_mesh(), self.frame, axis_top_v=self._axis_top_v())
                else:
                    self.solid_poly, self.diag, err = pottery_processor.run_6step_pipeline(
                        self.profile_uv, hull_ratio=self.spin_ratio.value())
            except Exception as e:
                err = f"Profile error: {e}"
            if err:
                if self.profile_uv is not None and len(self.profile_uv) < 10:
                    err = "The slice misses the vessel at this angle – rotate the angle."
                self.lbl_profile.setText(f"⚠ {err}")
                self.log(f"Angle {self.spin_angle.value()}°: {err}")
            elif self.diag.get('skipped_steps'):
                self.lbl_profile.setText(f"{len(self.profile_uv):,} slice points\n"
                                         f"Scanned walls filled (Steps 3–5 not needed)")
            else:
                self.lbl_profile.setText(
                    f"{len(self.profile_uv):,} slice points\n"
                    f"Wall thickness: {self.diag.get('measured_thickness', 0):.1f} mm")
        else:
            self.lbl_profile.setText("Set a plane to see the profile.")

        self.update_left_side()
        self.update_handle()
        self._update_handle_controls()
        self.dirty_views = {'scheme', 'step', 'grid'}
        self._render_dirty_views()
        if redraw_3d:
            self._draw_slice_3d()
            self.plotter.render()

    def _render_dirty_views(self, *args):
        """Redraws only the visible 2D tab; the others are redrawn when they are opened."""
        current = self.tabs.currentIndex()
        for key, index, render in (('scheme', 1, self.render_scheme),
                                   ('step', 2, self.render_selected_step),
                                   ('grid', 3, self.render_grid_view)):
            if key in self.dirty_views and current == index:
                render()

    def active_points(self, exclude_handle=False):
        """Aligned points without the ones removed by "Lasso Clean Noise"
        (and, if asked, without the lassoed handle's points)."""
        mask = self.keep_mask
        if exclude_handle and self.handle_mask3d is not None:
            mask = (np.ones(len(self.aligned_points), dtype=bool) if mask is None else mask) & ~self.handle_mask3d
        if mask is None or mask.all():
            return self.aligned_points
        return self.aligned_points[mask]

    def section_mesh(self):
        """The aligned mesh for cutting, without triangles that touch removed (noise) or handle
        vertices. Cached until the alignment, the noise or the handle changes."""
        import trimesh
        vmask = np.ones(len(self.aligned_points), dtype=bool) if self.keep_mask is None else self.keep_mask.copy()
        if self.handle_mask3d is not None:
            vmask &= ~self.handle_mask3d
        key = (id(self.aligned_points), hash(np.packbits(vmask).tobytes()))
        if self._section_mesh is None or self._section_mesh[0] != key:
            faces = self.mesh_faces[np.all(vmask[self.mesh_faces], axis=1)]
            self._section_mesh = (key, trimesh.Trimesh(vertices=self.aligned_points, faces=faces, process=False))
        return self._section_mesh[1]

    def _axis_top_v(self):
        """Height (v) where the axis meets the rim line, or None (then the top of the section)."""
        if self.frame is None or self.rim_circle is None:
            return None
        rim_left, rim_right = self.rim_points_uv()
        if rim_left is None:
            return None
        return pottery_processor.rim_line_v(rim_left, rim_right)(0.0)

    # ------------------------------------------------------------------ Handle
    # Two angles: the handle is lassoed at its own angle (seen side-on); the cross-section is taken
    # at a nearby angle where the handle is absent. Both slicing frames rotate around the same axis,
    # so the handle's uv coordinates at its angle are exactly the handle rotated onto the section.
    def _reset_handle(self, reason=None):
        """Forgets the handle lasso, its angle, section line and left-side copy."""
        if reason and self.handle_lasso_uv is not None:
            self.log(f"Handle cleared because {reason}.")
        self.handle_lasso_uv = None
        self.handle_outline_uv = None
        self.handle_angle = None
        self.handle_frame = None
        self.handle_mask3d = None
        self.handle_free = None
        self.handle_on_left = False
        self.section_line_uv = None
        self.handle_sec = None
        self.lbl_handle.setText("")

    def set_handle(self, lasso_uv):
        """Marks the handle at the current angle and moves the section to the nearest angle without it."""
        frame = self.frame
        mask3d = pottery_processor.lasso_point_mask(self.aligned_points, frame, lasso_uv, side='right')
        if self.keep_mask is not None:
            mask3d &= self.keep_mask
        outline = pottery_processor.handle_outline(self.aligned_points[mask3d], frame, lasso_uv) \
            if mask3d.sum() >= 4 else None
        if outline is None:
            self.lbl_handle.setText("⚠ No handle points inside the lasso – lasso the handle on the right side.")
            return
        self.handle_lasso_uv = np.asarray(lasso_uv, dtype=float)
        self.handle_outline_uv = outline
        self.handle_angle = self.spin_angle.value()
        self.handle_frame = frame
        self.handle_mask3d = mask3d
        self.section_line_uv = None
        self.handle_sec = None
        self.handle_free = pottery_processor.handle_free_angle(
            self.aligned_points[mask3d], frame['origin'], frame['a'], self.handle_angle)
        self.log(f"Handle marked at {self.handle_angle}° ({int(mask3d.sum()):,} points).")
        if self.chk_two_angles.isChecked():
            self._set_angle_quietly(self.handle_free)
            self.log(f"Section moved to {self.handle_free}°, the nearest angle without the handle.")
        self.update_profile()

    def _set_angle_quietly(self, angle):
        """Sets the Angle without triggering the delayed profile update (the caller updates)."""
        self.spin_angle.blockSignals(True)
        self.spin_angle.setValue(int(angle) % 360)
        self.spin_angle.blockSignals(False)

    def on_two_angles_changed(self, checked):
        self.log(f"Section at a nearby angle: {'yes (two angles)' if checked else 'no (one angle)'}")
        if self.handle_lasso_uv is None:
            return
        # Move between the handle angle and the nearest angle without the handle
        self._set_angle_quietly(self.handle_free if checked else self.handle_angle)
        self.update_profile()

    def update_handle(self):
        """Status of the handle for the current section angle."""
        if self.frame is None or self.handle_lasso_uv is None:
            return
        # Does the current section still cut through the handle?
        pts = self.aligned_points[self.handle_mask3d]
        uv, w = pottery_processor.points_to_uv(pts, self.frame)
        cut = int(np.sum((np.abs(w) < 2.0) & (uv[:, 0] >= 0)))
        delta = (self.spin_angle.value() - self.handle_angle + 180) % 360 - 180
        if delta == 0:
            lines = [f"Handle and section at {self.handle_angle}°"]
        else:
            lines = [f"Handle at {self.handle_angle}° · section at {self.spin_angle.value()}° ({delta:+d}°)"]
        # In the one-angle method the section is at the handle on purpose
        if cut > 20 and self.chk_two_angles.isChecked():
            lines.append("⚠ The section cuts through the handle – move the Angle a little further, "
                         "keeping it close to the handle.")
        if self.section_line_uv is not None and self.handle_sec is None:
            lines.append("⚠ The section line does not cross the handle – draw it again.")
        elif self.handle_sec is not None:
            b = self.handle_sec['polygon'].bounds
            lines.append(f"Handle section: {b[2] - b[0]:.1f} × {b[3] - b[1]:.1f} mm")
        else:
            lines.append("Draw the section line across the handle.")
        self.lbl_handle.setText("\n".join(lines))

    # ------------------------------------------------------------------ Texture lines & saving
    def _reset_texture(self, reason=None):
        """Forgets the texture lines and the surface treatment areas (stored in uv of the old frame)."""
        if reason and self.texture_lines_uv:
            self.log(f"Texture lines cleared because {reason}.")
        if reason and self.treatments:
            self.log(f"Surface treatments cleared because {reason}.")
        self.texture_lines_uv = []
        self.treatments = []
        if hasattr(self, 'list_treat'):
            self._refresh_treat_list(-1)

    def undo_texture_line(self):
        if self.texture_lines_uv:
            self.texture_lines_uv.pop()
        self._update_handle_controls()
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    def save_scheme_image(self):
        """Saves the Scheme as it looks (without helper markings) as PNG or PDF at 300 dpi.
        Default name: the STL file name + '_scheme', in the STL's folder."""
        if self.frame is None:
            return
        base = os.path.splitext(os.path.basename(self.stl_file_path))[0] or "pottery"
        default = os.path.join(os.path.dirname(self.stl_file_path), f"{base}_scheme.png")
        path, chosen = QFileDialog.getSaveFileName(self, "Save Scheme Image", default,
                                                   "PNG Image (*.png);;PDF Document (*.pdf)")
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".pdf" if "pdf" in chosen.lower() else ".png"
        self.set_interaction(None)
        self._exporting = True
        try:
            self.render_scheme()
            self.fig_scheme.savefig(path, dpi=300, bbox_inches='tight', facecolor='white')
            self.log(f"Scheme saved: {path}")
            QMessageBox.information(self, "Save Scheme Image", f"Scheme saved to:\n{path}")
        except Exception as e:
            QMessageBox.critical(self, "Save Scheme Image", f"Could not save the image:\n{e}")
        finally:
            self._exporting = False
            self.render_scheme()

    def clear_handle(self):
        self.set_interaction(None)
        self._reset_handle()
        self.log("Handle cleared.")
        self.update_profile()

    def toggle_handle_left(self):
        self.handle_on_left = self.btn_handle_left.isChecked()
        self._update_handle_controls()
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    def restore_points(self):
        if self.keep_mask is not None:
            self.log(f"Restored {int(np.sum(~self.keep_mask)):,} removed points.")
            self.keep_mask[:] = True
        self.update_profile()

    # ------------------------------------------------------------------ Drawing interactions
    def set_interaction(self, mode):
        """Starts/stops a drawing tool on the 2D views: 'handle' / 'noise' lasso, 'section' line."""
        if mode is not None and mode == self.interaction:
            mode = None
        # The selected treatment's outline shows only while the treatment lasso is on
        outline_changes = (mode == 'treatment') != (self.interaction == 'treatment') and self.treatments
        self.interaction = mode
        if outline_changes:
            self.dirty_views.add('scheme')
            self._render_dirty_views()
        self._line_start = None
        if mode in ('section', 'texture', 'treatment'):
            self.tabs.setCurrentIndex(1)
        elif mode is not None and self.tabs.currentIndex() not in (1, 2):
            self.tabs.setCurrentIndex(1)
        self._attach_selector('scheme')
        self._attach_selector('step')
        self._update_handle_controls()

    def _attach_selector(self, which):
        """(Re)creates the lasso on one canvas; needed after every ax.clear()."""
        old = self.selectors.pop(which, None)
        if old is not None:
            try:
                old.disconnect_events()
            except Exception:
                pass
        if self.interaction not in ('handle', 'noise', 'treatment'):
            return
        if self.interaction == 'treatment' and which != 'scheme':
            return   # treatment areas are drawn on the Scheme only
        ax = self.ax_scheme if which == 'scheme' else self.ax_step
        color = {'handle': '#d9534f', 'noise': '#f0ad4e', 'treatment': '#2e6fd8'}[self.interaction]
        self.selectors[which] = LassoSelector(
            ax, lambda verts, w=which: self.on_lasso(verts, w), props={'color': color, 'linewidth': 2})

    def on_lasso(self, verts, which):
        if self.frame is None or len(verts) < 3:
            return
        verts = np.asarray(verts, dtype=float)
        # The scheme is in drawing coordinates, the Step Inspector in uv
        lasso_uv = pottery_processor.drawing_to_uv(verts, self.frame) if which == 'scheme' else verts
        if self.interaction == 'treatment':
            # The tool stays on for more areas until its button is clicked again
            if which == 'scheme':
                self.add_treatment(lasso_uv)
            return
        if self.interaction == 'handle':
            if np.all(lasso_uv[:, 0] < 0):
                self.lbl_handle.setText("⚠ Lasso the handle on the right side of the scheme.")
                return
            if self.handle_lasso_uv is not None:
                # A new lasso replaces the handle: forget the old one first so its points
                # are back in the slice at the current angle
                self._reset_handle()
                self.update_profile()
            self.set_interaction(None)
            self.set_handle(lasso_uv)
        elif self.interaction == 'noise':
            # Right side: points of the profile slice; left side (not symmetrical): the real left half
            remove = pottery_processor.lasso_point_mask(self.aligned_points, self.frame, lasso_uv,
                                                        side='right', slab=2.0)
            if not self.chk_symmetrical.isChecked():
                remove |= pottery_processor.lasso_point_mask(self.aligned_points, self.frame, lasso_uv, side='left')
            remove &= self.keep_mask
            self.keep_mask &= ~remove
            self.log(f"Clean noise: removed {int(np.sum(remove)):,} points.")
            self.update_profile()

    def on_scheme_press(self, event):
        """Click-drag straight lines on the Scheme: the handle section line or texture lines."""
        if self.interaction not in ('section', 'texture') or event.inaxes is not self.ax_scheme \
                or event.button != 1:
            return
        if self.canvas_scheme.widgetlock.locked():
            return   # the toolbar's zoom/pan is active
        self._line_start = (event.xdata, event.ydata)
        style = 'r-' if self.interaction == 'section' else 'b--'
        self._temp_line, = self.ax_scheme.plot([event.xdata] * 2, [event.ydata] * 2, style, lw=2)
        self.canvas_scheme.draw_idle()

    def on_scheme_motion(self, event):
        if self._line_start is None or event.inaxes is not self.ax_scheme or self._temp_line is None:
            return
        self._temp_line.set_data([self._line_start[0], event.xdata], [self._line_start[1], event.ydata])
        self.canvas_scheme.draw_idle()

    def on_scheme_release(self, event):
        if self._line_start is None or self.interaction not in ('section', 'texture'):
            return
        end = (event.xdata, event.ydata) if event.inaxes is self.ax_scheme else None
        start, self._line_start = self._line_start, None
        self._temp_line = None
        if end is None or np.hypot(end[0] - start[0], end[1] - start[1]) < 1.0:
            self.render_scheme()
            return
        if self.interaction == 'texture':
            # Stored in uv so the lines stay on the vessel if the drawing's tilt changes;
            # the tool stays on for more lines until its button is clicked again
            self.texture_lines_uv.append(pottery_processor.drawing_to_uv([start, end], self.frame))
            self._update_handle_controls()
            self.render_scheme()
            return
        # uv is shared by the section frame and the handle frame (same axis), so the line drawn on
        # the rotated handle cuts the real handle at its own angle
        self.section_line_uv = pottery_processor.drawing_to_uv([start, end], self.frame)
        self.handle_sec = None
        try:
            self.handle_sec = pottery_processor.handle_section(
                self.active_points(), self.handle_frame, self.handle_lasso_uv, self.section_line_uv)
        except Exception as e:
            self.log(f"Handle section error: {e}")
        self.log("Handle section line drawn." if self.handle_sec is not None
                 else "Handle section line does not cross the handle.")
        self.set_interaction(None)
        self.update_handle()
        self._update_handle_controls()
        self.dirty_views.add('scheme')
        self._render_dirty_views()

    # ------------------------------------------------------------------ Left side
    def rim_points_uv(self):
        """Left and right ends of the rim line (uv).
        Right end: where the rim circle crosses the slicing plane (or the top of the profile if no rim plane).
        Left end: the mirror of the right end for a symmetrical vessel, else the real rim crossing."""
        if self.frame is None:
            return None, None
        ip = None
        if self.rim_circle is not None:
            ip = pottery_processor.circle_slice_intersections(*self.rim_circle, self.frame)
        if ip is not None:
            right, left = ip[1], ip[0]
        else:
            polys = _polygons(self.solid_poly)
            if not polys:
                return None, None
            coords = np.array(max(polys, key=lambda p: p.area).exterior.coords)
            right = coords[np.argmax(coords[:, 1])]
            left = None
        if self.chk_symmetrical.isChecked() or left is None:
            left = np.array([-right[0], right[1]])
        return np.asarray(left, dtype=float), np.asarray(right, dtype=float)

    def update_left_side(self):
        """Non-symmetrical vessels: outline of the real left half (computed per angle).
        Symmetrical vessels are mirrored at drawing time and need nothing here."""
        self.left_lines_uv = []
        self.left_region_uv = None
        if self.frame is None or self.chk_symmetrical.isChecked():
            return
        try:
            rim_v = pottery_processor.rim_line_v(*self.rim_points_uv())
            self.left_lines_uv, self.left_region_uv = pottery_processor.half_view(
                self.active_points(), self.frame, rim_v=rim_v)
        except Exception as e:
            self.log(f"Left side error: {e}")

    def left_side_lines_uv(self):
        """Lines of the left (external) side of the scheme, in uv."""
        if not self.chk_symmetrical.isChecked():
            return self.left_lines_uv
        polys = _polygons(self.solid_poly)
        if not polys:
            return []
        main = max(polys, key=lambda p: p.area)
        outer = self.diag.get('outer_coords')
        if outer is None or self.diag.get('skipped_steps'):
            outer = pottery_processor.outer_wall_coords(main)
        return [LineString(pottery_processor.mirror_uv(outer))]

    # ------------------------------------------------------------------ Scheme
    def render_scheme(self):
        """Final drawing (drawing coordinates: alignment plane horizontal)."""
        self.dirty_views.discard('scheme')
        ax = self.ax_scheme
        ax.clear()
        ax.axis('off')
        if self.frame is None or self.profile_uv is None or len(self.profile_uv) == 0:
            self.canvas_scheme.draw()
            return
        fr = self.frame

        # Right side: handle in external view (outline); drawn first so the section covers its roots
        if self.handle_outline_uv is not None:
            self._plot_outline(ax, self.handle_outline_uv, fr)

        # Surface treatments (slip / burnish), before the section so the section covers the handle roots
        self._draw_treatments(ax, fr)

        # Right side: filled cross-section
        polys = _polygons(self.solid_poly)
        for poly in polys:
            self._fill_section(ax, pottery_processor.geometry_uv_to_drawing(poly, fr))
        if not polys:
            pts = pottery_processor.uv_to_drawing(self.profile_uv, fr)
            ax.plot(pts[:, 0], pts[:, 1], 'k.', markersize=1)

        # Left side: external view (outline only)
        v_bottom = self.profile_uv[:, 1].min()
        for line in self.left_side_lines_uv():
            d = pottery_processor.uv_to_drawing(np.array(line.coords), fr)
            ax.plot(d[:, 0], d[:, 1], 'k-', lw=1.2)
            v_bottom = min(v_bottom, np.array(line.coords)[:, 1].min())

        # Rim line across both sides (possibly tilted)
        rim_left, rim_right = self.rim_points_uv()
        v_top = self.profile_uv[:, 1].max()
        if rim_left is not None:
            seg = pottery_processor.uv_to_drawing([rim_left, rim_right], fr)
            ax.plot(seg[:, 0], seg[:, 1], 'k-', lw=1.2)
            v_top = pottery_processor.rim_line_v(rim_left, rim_right)(0.0)

        # Symmetry axis (dash-dot) from the bottom up to the rim line
        axis_seg = pottery_processor.uv_to_drawing([[0, v_bottom], [0, v_top]], fr)
        ax.plot(axis_seg[:, 0], axis_seg[:, 1], 'k-.', lw=1)

        # Handle copy on the left side (symmetrical vessels)
        if self.handle_outline_uv is not None and self.handle_on_left and self.chk_symmetrical.isChecked():
            self._plot_outline(ax, pottery_processor.mirror_uv(self.handle_outline_uv), fr)

        self._draw_handle_section(ax, fr)

        # Texture / decoration lines
        for line in self.texture_lines_uv:
            d = pottery_processor.uv_to_drawing(line, fr)
            ax.plot(d[:, 0], d[:, 1], 'k-', lw=1.2)

        # While the tools are active, show what the user is working on (never in the saved image)
        if not self._exporting and self.handle_lasso_uv is not None and self.interaction is None \
                and self.handle_outline_uv is None:
            lasso = pottery_processor.uv_to_drawing(np.vstack([self.handle_lasso_uv, self.handle_lasso_uv[:1]]), fr)
            ax.plot(lasso[:, 0], lasso[:, 1], 'r--', lw=1)

        # Extent of the drawing so far (before the labels)
        ax.relim()
        x0, y0, x1, y1 = ax.dataLim.x0, ax.dataLim.y0, ax.dataLim.x1, ax.dataLim.y1
        height = max(y1 - y0, 1.0)

        # Rim diameter (only when the rim plane was set with picked points)
        text_top = y1
        if self.rim_circle is not None and rim_left is not None:
            seg = pottery_processor.uv_to_drawing([rim_left, rim_right], fr)
            ty = seg[:, 1].max() + height * 0.02
            ax.text(seg[1, 0], ty, f"Rim Diameter: {self.rim_circle[1] * 2 / 10:.1f} cm",
                    ha='right', va='bottom', fontsize=10, color='black')
            text_top = max(text_top, ty + height * 0.05)

        # 10 cm scale bar (alternating black/white centimetres) under the vessel, centred on the axis
        bar_w = 100.0
        bar_h = max(height * 0.015, 1.0)
        bar_x = axis_seg[0, 0] - bar_w / 2
        bar_y = y0 - height * 0.08
        for i in range(10):
            ax.add_patch(patches.Rectangle((bar_x + i * 10, bar_y), 10, bar_h,
                                           facecolor='k' if i % 2 == 0 else 'w', edgecolor='k', linewidth=0.8))
        ax.text(bar_x, bar_y - bar_h * 1.2, "0", ha='center', va='top', fontsize=10)
        ax.text(bar_x + bar_w, bar_y - bar_h * 1.2, "10 cm", ha='center', va='top', fontsize=10)

        # Room for the labels (text is not part of the automatic limits)
        margin = height * 0.04
        ax.set_xlim(min(x0, bar_x) - margin, max(x1, bar_x + bar_w) + margin)
        ax.set_ylim(bar_y - bar_h * 1.2 - height * 0.06, text_top + margin)
        ax.set_aspect('equal')
        self.canvas_scheme.draw()
        self._attach_selector('scheme')

    @staticmethod
    def _plot_outline(ax, poly_uv, fr, lw=1.2):
        d = pottery_processor.geometry_uv_to_drawing(poly_uv, fr)
        for ring in [d.exterior, *d.interiors]:
            ax.plot(*ring.xy, 'k-', lw=lw)

    def _draw_handle_section(self, ax, fr):
        """Filled handle section above the handle, a dashed leader to the section line,
        and short marks where the line crosses the handle."""
        if self.section_line_uv is None:
            return
        line_d = pottery_processor.uv_to_drawing(self.section_line_uv, fr)
        if self.handle_sec is None:
            if not self._exporting:
                ax.plot(line_d[:, 0], line_d[:, 1], 'r:', lw=1)   # invalid line: show it faintly
            return
        # Section axes in the drawing: t along the drawn line, s perpendicular to it
        t_dir = line_d[1] - line_d[0]
        t_dir /= np.linalg.norm(t_dir)
        s_dir = np.array([-t_dir[1], t_dir[0]])
        poly = self.handle_sec['polygon']
        sec = np.array(poly.exterior.coords)
        sec_d = np.outer(sec[:, 0], t_dir) + np.outer(sec[:, 1], s_dir)
        mid = line_d.mean(axis=0)
        # Above the handle: its top (drawing y) plus a gap
        handle_d = pottery_processor.geometry_uv_to_drawing(self.handle_outline_uv, fr)
        top = handle_d.bounds[3]
        gap = max(8.0, 0.6 * np.ptp(sec_d[:, 1]))
        center = np.array([mid[0], top + gap + (sec_d[:, 1].max() - sec_d[:, 1].min()) / 2])
        sec_d = sec_d - (sec_d.max(axis=0) + sec_d.min(axis=0)) / 2 + center
        self._fill_section(ax, Polygon(sec_d))
        ax.plot([mid[0], mid[0]], [mid[1], sec_d[:, 1].min()], 'k--', lw=0.6)
        # Cut marks: the drawn line, limited to the handle's width
        half = (poly.bounds[2] - poly.bounds[0]) / 2 + 2.0
        marks = np.array([mid - t_dir * half, mid + t_dir * half])
        ax.plot(marks[:, 0], marks[:, 1], 'k-', lw=0.8)

    def render_selected_step(self, *args):
        """Renders a single pipeline step in the Step Inspector (uv coordinates: axis at u = 0)."""
        self.dirty_views.discard('step')
        ax = self.ax_step
        ax.clear()
        diag = self.diag
        if not diag:
            self.lbl_step_info.setText("")
            self.canvas_step.draw()
            return
        step = self.combo_step.currentIndex()
        empty = np.empty((0, 2))
        info = ""

        if diag.get('skipped_steps') and 2 <= step <= 4:
            ax.text(0.5, 0.5, "Not used:\nthe inner wall is fully scanned,\nso it is not completed.",
                    transform=ax.transAxes, ha='center', va='center', fontsize=12, color='#55755b')
            ax.set_axis_off()
            ax.set_title(STEP_NAMES[step], fontsize=12, fontweight='bold')
            self.lbl_step_info.setText("Inner wall fully scanned: Steps 3–5 are skipped; Step 6 shows the scanned section.")
            self.canvas_step.draw()
            return

        if step == 0:
            raw = diag.get('raw_points', empty)
            cln = diag.get('cleaned_points', empty)
            rej = diag.get('rejected_points', empty)
            if len(rej) > 0:
                ax.plot(rej[:, 0], rej[:, 1], 'r.', markersize=5, label=f'Handle ({len(rej)} pts)')
            ax.plot(cln[:, 0], cln[:, 1], 'b.', markersize=3, label=f'Vessel body ({len(cln)} pts)')
            info = f"Total points: {len(raw)} | Body kept: {len(cln)} | Handle: {len(rej)}"
        elif step == 1:
            coords = diag.get('coords', empty)
            cln = diag.get('cleaned_points', empty)
            if diag.get('filled_section'):
                # Inner wall fully scanned: the section painted from the mesh cut
                for poly in _polygons(diag.get('solid_poly')):
                    ax.fill(*poly.exterior.xy, color='#555555', alpha=0.8)
                    for interior in poly.interiors:
                        ax.fill(*interior.xy, color='white')
                ax.plot(cln[:, 0], cln[:, 1], '.', color='#2e6fd8', markersize=1, label='Section lines (mesh cut)')
                info = "Filled section: everything enclosed by the scanned walls and the axis"
            else:
                ax.plot(cln[:, 0], cln[:, 1], '.', color='#b0c8d8', markersize=2, label='Points')
                if len(coords) > 0:
                    ax.plot(coords[:, 0], coords[:, 1], 'g-', lw=2.5, label='Concave hull')
                    ax.plot(coords[:, 0], coords[:, 1], 'ko', markersize=3, label=f'Hull vertices ({len(coords)})')
                info = f"Concave hull vertices: {len(coords)} | Ratio: {self.spin_ratio.value():.2f}"
        elif step == 2:
            out_c = diag.get('outer_coords', empty)
            inn_c = diag.get('inner_coords', empty)
            if len(out_c) > 0:
                ax.plot(out_c[:, 0], out_c[:, 1], 'b-', lw=3, label=f'Outer wall ({len(out_c)} pts)')
            if len(inn_c) > 0:
                ax.plot(inn_c[:, 0], inn_c[:, 1], 'r-', lw=3, label=f'Scanned inner wall ({len(inn_c)} pts)')
            if 'rim_peak' in diag:
                ax.plot(*diag['rim_peak'], 'm*', markersize=14, label='Rim peak')
            if 'bottom_center' in diag:
                ax.plot(*diag['bottom_center'], 'cD', markersize=10, label='Bottom center')
            info = f"Outer wall: {len(out_c)} pts | Inner wall: {len(inn_c)} pts"
        elif step == 3:
            out_c = diag.get('outer_coords', empty)
            inn_c = diag.get('inner_coords', empty)
            s_pts = diag.get('inner_sampled_pts', empty)
            dists = diag.get('distances', [])
            if len(out_c) > 0:
                ax.plot(out_c[:, 0], out_c[:, 1], 'b-', lw=2, label='Outer wall')
            if len(inn_c) > 0:
                ax.plot(inn_c[:, 0], inn_c[:, 1], 'k--', lw=1, alpha=0.5, label='Inner wall')
            if len(s_pts) > 0:
                ax.plot(s_pts[:, 0], s_pts[:, 1], 'ro', markersize=5, label=f'Sampled points ({len(s_pts)})')
                line = diag.get('outer_line')
                if line is not None:
                    for pt in s_pts:
                        proj = line.interpolate(line.project(Point(pt)))
                        ax.plot([pt[0], proj.x], [pt[1], proj.y], 'r:', lw=1.2)
            rng = f"{min(dists):.1f} – {max(dists):.1f} mm" if dists else "N/A"
            info = (f"Thickness: {diag.get('measured_thickness', 0):.2f} mm "
                    f"(median of {len(dists)} points, range {rng})")
        elif step == 4:
            out_c = diag.get('outer_coords', empty)
            off_c = diag.get('inner_offset_coords', empty)
            bz = diag.get('inner_base_z', 0.0)
            if len(out_c) > 0:
                ax.plot(out_c[:, 0], out_c[:, 1], 'b-', lw=2, label='Outer wall')
            if len(off_c) > 0:
                ax.plot(off_c[:, 0], off_c[:, 1], 'g-', lw=3, label='Synthetic inner wall')
            ax.axhline(bz, color='orange', linestyle='--', lw=2, label='Base floor level')
            info = f"Offset: {diag.get('measured_thickness', 0):.2f} mm inwards | Floor at {bz:.1f} mm"
        elif step == 5:
            for poly in _polygons(diag.get('solid_poly')):
                ax.fill(*poly.exterior.xy, color='#222222', alpha=0.85)
                ax.plot(*poly.exterior.xy, 'k-', lw=1.5)
            ring = diag.get('ring', empty)
            if len(ring) > 0:
                ax.plot(ring[:, 0], ring[:, 1], 'm--', lw=1, alpha=0.6, label=f'Assembly ring ({len(ring)} nodes)')
            sp = diag.get('solid_poly')
            info = f"Polygon area: {sp.area if sp is not None else 0:.1f} mm²"

        ax.axvline(0, color='k', linestyle='-.', lw=1, label='Symmetry axis')
        ax.set_title(STEP_NAMES[step], fontsize=12, fontweight='bold')
        ax.set_xlabel("distance from axis (mm)")
        ax.set_ylabel("along axis (mm)")
        ax.set_aspect('equal')
        ax.grid(True, linestyle=':', alpha=0.6)
        if step == 0 and self.handle_outline_uv is not None:
            # The handle is not in this slice; show where it sits (rotated from its own angle)
            for k, ring in enumerate([self.handle_outline_uv.exterior, *self.handle_outline_uv.interiors]):
                ax.plot(*ring.xy, 'r-', lw=1,
                        label=f'Handle (from {self.handle_angle}°)' if k == 0 else None)
        ax.legend(loc='best', fontsize=9)
        self.lbl_step_info.setText(info)
        self.canvas_step.draw()
        self._attach_selector('step')

    def render_grid_view(self):
        """All 6 pipeline steps side by side."""
        self.dirty_views.discard('grid')
        self.fig_grid.clear()
        diag = self.diag
        if not diag:
            self.canvas_grid.draw()
            return
        axes = self.fig_grid.subplots(2, 3)
        empty = np.empty((0, 2))
        out_c = diag.get('outer_coords', empty)

        ax = axes[0, 0]
        ax.set_title("1. Raw points & handle", fontsize=10, fontweight='bold')
        rej = diag.get('rejected_points', empty)
        cln = diag.get('cleaned_points', empty)
        if len(rej) > 0:
            ax.plot(rej[:, 0], rej[:, 1], 'r.', markersize=2)
        if len(cln) > 0:
            ax.plot(cln[:, 0], cln[:, 1], 'b.', markersize=2)

        ax = axes[0, 1]
        coords = diag.get('coords', empty)
        if diag.get('filled_section'):
            ax.set_title("2. Filled section (mesh cut)", fontsize=10, fontweight='bold')
            for poly in _polygons(diag.get('solid_poly')):
                ax.fill(*poly.exterior.xy, color='#555555')
        else:
            ax.set_title(f"2. Concave hull (ratio={self.spin_ratio.value():.2f})", fontsize=10, fontweight='bold')
        if len(coords) > 0 and not diag.get('filled_section'):
            ax.plot(coords[:, 0], coords[:, 1], 'g-', lw=2)
            ax.plot(coords[:, 0], coords[:, 1], 'k.', markersize=3)

        ax = axes[0, 2]
        ax.set_title("3. Outer vs inner split", fontsize=10, fontweight='bold')
        inn_c = diag.get('inner_coords', empty)
        if len(out_c) > 0:
            ax.plot(out_c[:, 0], out_c[:, 1], 'b-', lw=2)
        if len(inn_c) > 0:
            ax.plot(inn_c[:, 0], inn_c[:, 1], 'r-', lw=2)
        if 'rim_peak' in diag:
            ax.plot(*diag['rim_peak'], 'm*', markersize=8)
        if 'bottom_center' in diag:
            ax.plot(*diag['bottom_center'], 'cD', markersize=6)

        ax = axes[1, 0]
        ax.set_title(f"4. Thickness: {diag.get('measured_thickness', 0):.2f} mm", fontsize=10, fontweight='bold')
        s_pts = diag.get('inner_sampled_pts', empty)
        if len(out_c) > 0:
            ax.plot(out_c[:, 0], out_c[:, 1], 'b-', lw=1.5)
        if len(s_pts) > 0:
            ax.plot(s_pts[:, 0], s_pts[:, 1], 'ro', markersize=3)

        ax = axes[1, 1]
        ax.set_title("5. Offset & base clip", fontsize=10, fontweight='bold')
        off_c = diag.get('inner_offset_coords', empty)
        if len(out_c) > 0:
            ax.plot(out_c[:, 0], out_c[:, 1], 'b-', lw=1.5)
        if len(off_c) > 0:
            ax.plot(off_c[:, 0], off_c[:, 1], 'g-', lw=2)
        if 'inner_base_z' in diag:
            ax.axhline(diag['inner_base_z'], color='orange', linestyle='--')

        ax = axes[1, 2]
        ax.set_title("6. Solid polygon", fontsize=10, fontweight='bold')
        for poly in _polygons(diag.get('solid_poly')):
            ax.fill(*poly.exterior.xy, color='black', alpha=0.85)

        if diag.get('skipped_steps'):
            for ax, title in ((axes[0, 2], "3. Outer vs inner split"), (axes[1, 0], "4. Thickness"),
                              (axes[1, 1], "5. Offset & base clip")):
                ax.set_title(f"{title}\n(not used – inner wall scanned)", fontsize=10, fontweight='bold', color='#8aa58f')
                ax.set_axis_off()

        for ax in axes.flat:
            ax.axvline(0, color='gray', linestyle='-.', lw=0.8)
            ax.set_aspect('equal')
            ax.grid(True, linestyle=':', alpha=0.5)
        self.fig_grid.tight_layout()
        self.canvas_grid.draw()

    def closeEvent(self, event):
        try:
            self.plotter.close()
        except Exception:
            pass
        super().closeEvent(event)


REQUIRED_FOLDER = r"C:\p"
SUPPORT_MESSAGE = "ERROR - call Paz Burstein 0523423548 for technical support"


if __name__ == '__main__':
    app = QApplication(sys.argv)
    # The program runs only on a computer where the folder C:\p exists
    if not os.path.isdir(REQUIRED_FOLDER):
        QMessageBox.critical(None, "Pottery Studio", SUPPORT_MESSAGE)
        sys.exit(1)
    window = PotteryStudio()
    window.show()
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        window.load_stl(sys.argv[1])
    sys.exit(app.exec_())
