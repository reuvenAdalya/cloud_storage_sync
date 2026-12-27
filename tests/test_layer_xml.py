# -*- coding: utf-8 -*-
"""What may leave the computer inside a QLR / QML. No QGIS needed.

    python tests/test_layer_xml.py
"""

import os
import sys
import unittest
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from cloud_storage_sync import layer_xml  # noqa: E402

BASE = "https://pub-x.r2.dev"


def body(icon):
    """The part that QGIS writes both in a layer and in a saved style."""
    return f"""
  <userNotes value="SECRET note"/>
  <attributeactions><actionsetting action="SECRET code"/></attributeactions>
  <editform>C:/SECRET/form.ui</editform>
  <editforminitcode>SECRET = 1</editforminitcode>
  <attributeEditorForm><attributeEditorField name="שם"/>
    <attributeEditorQmlElement name="q">SECRET qml</attributeEditorQmlElement>
    <attributeEditorContainer><attributeEditorHtmlElement name="h">SECRET
    </attributeEditorHtmlElement></attributeEditorContainer>
  </attributeEditorForm>
  <customproperties><Option type="Map">
    <Option name="plugin/path" value="C:/SECRET"/>
    <Option name="userNotes" value="SECRET note"/>
    <Option name="variableNames" type="StringList"><Option value="v"/></Option>
    <Option name="variableValues" type="StringList"><Option value="7"/></Option>
  </Option></customproperties>
  <fieldConfiguration><field name="סוג"><editWidget type="ValueRelation">
    <config><Option type="Map">
      <Option name="Layer" value="lookup_id"/>
      <Option name="LayerSource" value="host=db password=SECRET"/>
      <Option name="DefaultRoot" value="D:\\SECRET"/>
      <Option name="Value" value="שם/כינוי"/></Option></config>
  </editWidget></field></fieldConfiguration>
  <referencedLayers><relation id="r" dataSource="C:/SECRET.gpkg"
    layerId="lookup_id"/></referencedLayers>
  <renderer-v2><symbols><symbol><layer class="SvgMarker">
    <Option type="Map"><Option name="name" value="{icon}"/>
    <Option name="size" value="4"/></Option></layer></symbol></symbols>
  </renderer-v2>"""


def qlr(name, icon="C:/SECRET/icon.svg", key=None):
    url = f"/vsicurl/{BASE}/{key or name}.fgb"
    return f"""<qlr><layer-tree-group name="">
 <layer-tree-layer id="{name}_id" name="{name}" source="./SECRET.gpkg"/>
</layer-tree-group><maplayers><maplayer><id>{name}_id</id>
<datasource>{url}</datasource><layername>{name}</layername>
<map-layer-style-manager current="default"><map-layer-style name="default"/>
<map-layer-style name="other"><qgis>{body(icon)}</qgis></map-layer-style>
</map-layer-style-manager>{body(icon)}</maplayer></maplayers></qlr>"""


class StripPrivate(unittest.TestCase):

    def clean(self, text):
        root = ET.fromstring(text)
        layer_xml.strip_private(root)
        return root, ET.tostring(root, encoding="unicode")

    def test_nothing_private_is_left(self):
        self.assertGreater(qlr("a").count("SECRET"), 20)
        _root, text = self.clean(qlr("a"))
        self.assertNotIn("SECRET", text)

    def test_the_useful_parts_stay(self):
        root, text = self.clean(qlr("a"))
        for wanted in ('name="other"', 'value="lookup_id"', 'value="שם/כינוי"',
                       "variableValues", 'value="7"', 'name="size"',
                       "attributeEditorField", 'layerId="lookup_id"'):
            self.assertEqual(text.count(wanted) > 0, True, wanted)
        tree = root.find(".//layer-tree-layer")
        self.assertEqual(tree.get("source"), root.findtext(".//datasource"))

    def test_icons(self):
        for before, after in (
                ("C:/SECRET/icon.svg", "icon.svg"),
                ("../../x/icon.svg", "icon.svg"),
                ("/home/u/icon.svg", "icon.svg"),
                ("gpsicons/plane.svg", "gpsicons/plane.svg"),
                ("base64:AAAA", "base64:AAAA"),
                ("https://a.b/c.svg", "https://a.b/c.svg")):
            root, _t = self.clean(qlr("a", before))
            icons = {o.get("value") for o in root.iter("Option")
                     if o.get("name") == "name"}
            self.assertEqual(icons, {after})

    def test_cleaning_twice_changes_nothing(self):
        _root, once = self.clean(qlr("a"))
        self.assertEqual(self.clean(once)[1], once)

    def test_leftovers_are_named(self):
        root = ET.fromstring(
            '<maplayer><mapTip>&lt;img src="file:///C:/x.png"&gt;</mapTip>'
            '<a href="https://ok.org/x"/><b v="base64:C:/"/></maplayer>')
        self.assertEqual(layer_xml.leftover_paths(root), ["mapTip"])


if __name__ == "__main__":
    unittest.main()
