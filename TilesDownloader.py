from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import *
import requests
import os
import tempfile
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
import processing


class LidarMosaicFromWFS(QgsProcessingAlgorithm):

    INPUT_WFS = 'INPUT_WFS'
    URL_FIELD = 'URL_FIELD'
    EXTENT_LAYER = 'EXTENT_LAYER'
    OUTPUT = 'OUTPUT'

    # -------------------------
    # QGIS REQUIRED METHODS
    # -------------------------
    def name(self):
        return "TilesDownloader"

    def displayName(self):
        return "WFS tiles downloader and merger (Float32)"

    def group(self):
        return "Custom scripts"

    def groupId(self):
        return "customscripts"

    def createInstance(self):
        return LidarMosaicFromWFS()

    # -------------------------
    def initAlgorithm(self, config=None):

        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT_WFS,
                'WFS tiles',
                [QgsProcessing.TypeVectorAnyGeometry]
            )
        )

        self.addParameter(
            QgsProcessingParameterField(
                self.URL_FIELD,
                'Field containing download URL',
                parentLayerParameterName=self.INPUT_WFS,
                type=QgsProcessingParameterField.Any
            )
        )

        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.EXTENT_LAYER,
                'AOI layer',
                [QgsProcessing.TypeVectorPolygon]
            )
        )

        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT,
                'Output mosaic (Float32)'
            )
        )

    # -------------------------
    def download_file(self, url, temp_dir):

        filename = os.path.join(temp_dir, os.path.basename(url))

        try:
            r = requests.get(url, stream=True, timeout=60)
            r.raise_for_status()

            with open(filename, 'wb') as f:
                for chunk in r.iter_content(8192):
                    f.write(chunk)

            return filename

        except Exception:
            return None

    # -------------------------
    def processAlgorithm(self, parameters, context, feedback):

        wfs = self.parameterAsSource(parameters, self.INPUT_WFS, context)
        url_field = self.parameterAsString(parameters, self.URL_FIELD, context)
        extent_source = self.parameterAsSource(parameters, self.EXTENT_LAYER, context)
        output = self.parameterAsOutputLayer(parameters, self.OUTPUT, context)

        # -------------------------
        # AOI
        # -------------------------
        aoi_geom = None

        for f in extent_source.getFeatures():
            g = f.geometry()
            aoi_geom = g if aoi_geom is None else aoi_geom.combine(g)

        if not aoi_geom:
            raise Exception("Empty AOI")

        # CRS ALIGNMENT
        transform = QgsCoordinateTransform(
            extent_source.sourceCrs(),
            wfs.sourceCrs(),
            QgsProject.instance()
        )

        aoi_geom.transform(transform)
        bbox = aoi_geom.boundingBox()

        # -------------------------
        # FAST SELECTION
        # -------------------------
        feedback.pushInfo("Selecting tiles...")

        request = QgsFeatureRequest().setFilterRect(bbox)

        urls = set()
        bbox_geom = QgsGeometry.fromRect(bbox)

        for f in wfs.getFeatures(request):

            if f.geometry().intersects(bbox_geom):

                u = f[url_field]
                if u:
                    urls.add(u)

        if not urls:
            raise Exception("No tiles found")

        feedback.pushInfo(f"{len(urls)} tiles selected")

        # -------------------------
        # TEMP DIR
        # -------------------------
        temp_dir = tempfile.mkdtemp(prefix="lidar_")

        downloaded = []

        try:

            # -------------------------
            # PARALLEL DOWNLOAD
            # -------------------------
            feedback.pushInfo("Downloading tiles...")

            def task(url):
                return self.download_file(url, temp_dir)

            with ThreadPoolExecutor(max_workers=8) as executor:

                futures = {executor.submit(task, u): u for u in urls}

                for i, future in enumerate(as_completed(futures)):

                    if feedback.isCanceled():
                        break

                    res = future.result()

                    if res:
                        downloaded.append(res)

                    feedback.setProgress(int((i / len(urls)) * 100))

            if not downloaded:
                raise Exception("No downloads succeeded")

            # -------------------------
            # MERGE FLOAT32 SAFE
            # -------------------------
            feedback.pushInfo("Merging Float32 rasters...")

            processing.run("gdal:merge", {
                "INPUT": downloaded,
                "OUTPUT": output,

                # IMPORTANT pour Float32 cohérent
                "DATA_TYPE": 5,   # Float32

                "NODATA_INPUT": None,
                "NODATA_OUTPUT": None,

                "OPTIONS": "COMPRESS=LZW|TILED=YES|BIGTIFF=YES"
            }, context=context, feedback=feedback)

            # -------------------------
            # ADD LAYER
            # -------------------------
            layer = QgsRasterLayer(output, "LiDAR mosaic")

            if layer.isValid():
                QgsProject.instance().addMapLayer(layer)
            else:
                raise Exception("Output raster invalid")

        finally:
            feedback.pushInfo("Cleaning temp files...")
            shutil.rmtree(temp_dir, ignore_errors=True)

        return {self.OUTPUT: output}