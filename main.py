import os
import yaml
import shutil
import questionary
from pathlib import Path
from datetime import datetime
from pydantic import BaseModel, Field
from jinja2 import Environment, FileSystemLoader
from typing import List, Any, Optional, Union, TypedDict

BASE_DIR: Path = Path(__file__).resolve().parent

IgnoreRemovedDeprecatedFields = True

class Attribute(BaseModel):
    name: str
    type: str
    optional: Optional[bool] = False
    default: Optional[Union[str, int, float, bool, datetime]] = None
    deprecated: Optional[bool] = False

class AttributeDict(TypedDict):
    name: str
    type: str
    optional: Optional[bool]
    default: Optional[Union[str, int, float, bool, datetime]]


class Record(BaseModel):
    name: str
    includes_datetime_field: bool = Field(False, description="Value to determine if to include 'from datetime import datetime' on the output file that contains the generated pydantic model")
    attributes: List[Attribute]


class RestfoolEnum(BaseModel):
    name: str
    enum_values: List[str]


class RestfoolException(Exception):
    "Base Exception class for all Restfool exception"



def generate_tracker_filename(datetime_obj: datetime) -> str:
    readable = datetime_obj.strftime("%Y-%m-%d_%H-%M-%S")
    timestamp = int(datetime_obj.timestamp())
    filename = f"{readable}__{timestamp}.yaml"
    return filename

def convert_yaml_to_record_objects(yaml_string: str) -> List[Record]:
    data: dict[str, Any] = yaml.safe_load(yaml_string)

    _records = data.get("records")
    if not _records:
        raise RestfoolException("Schema files must start with 'records'")

    records: List[Record] = []

    for record_name, _record in _records.items():
        attributes: List[Attribute] = []


        includes_datetime_field = False

        seen_attr_names: set[str] = set()

        for _attribute in _record["attributes"]:
            for attr_name, value in _attribute.items():
            
                if attr_name in seen_attr_names:
                    raise RestfoolException(
                        f"Duplicate attribute '{attr_name}' found in record '{record_name}'"
                    )
                seen_attr_names.add(attr_name)

                attr_type = value.pop("type", None)
                if not attr_type:
                    raise RestfoolException(f"Type is needed for every attribute: {attr_name}")

                if attr_type == "datetime":
                    includes_datetime_field = True

                field = Attribute(name=attr_name, type=attr_type, **value)
                attributes.append(field)

        record = Record(
            name=record_name,
            includes_datetime_field=includes_datetime_field,
            attributes=attributes
        )
        records.append(record)

    return records



def convert_yaml_to_restfool_enum_objects() -> None:
    pass


def compatibility_checker(updated_schema_records: List[Record]) -> None:
    TRACKER_OUTPUT = os.path.join(BASE_DIR, "tracker")

    # Create tracker directory if not exists
    if not os.path.exists(TRACKER_OUTPUT):
        os.mkdir(TRACKER_OUTPUT)


    dir_list = sorted(os.listdir(TRACKER_OUTPUT))
    if not dir_list:
        print("No tracker files found.")
        return

    most_recent_file = os.path.join(TRACKER_OUTPUT, dir_list[-1])
    with open(most_recent_file, "r") as f:
        yaml_string = f.read()

    tracker_records = convert_yaml_to_record_objects(yaml_string)

    tracker_record_map = {record.name: record for record in tracker_records}

    for record in updated_schema_records:
        if record.name not in tracker_record_map:
            print(f"New record added: {record.name.lower().capitalize()}")
            continue

        old_record = tracker_record_map[record.name]
        
        new_attrs = {attr.name: attr for attr in record.attributes}
        old_attrs = {attr.name: attr for attr in old_record.attributes}

        # Detect removed attributes by looping through the set of old attr and checking if each attribute in the old_attr is in the new attribute
        for name in old_attrs:
            if name not in new_attrs:
                old_attrs_deprecated = getattr(old_attrs["name"], "deprecated", False)


                # Only allow breaking change if the old attribute was marked as deprecated
                if old_attrs_deprecated:
                    message = (
                        f"⚠️  Are you sure? "
                        f"Ignoring removed/deprecated field '{name}' "
                        f"in '{record.name}' could break backwards compatibility."
                    )

                    confirm = questionary.confirm(message).ask()

                    if confirm:
                        continue
                    else:
                        raise RestfoolException(
                            f"🚨 Breaking change in '{record.name}': field '{name}' was removed."
                        )
                else:
                    raise RestfoolException(
                        f"🚨 Breaking change in '{record.name}': field '{name}' was removed."
                    )

        # Detect type or option changes
        for name, old_attr in old_attrs.items():
            new_attr = new_attrs.get(name)
            if not new_attr:
                continue

            if new_attr.type != old_attr.type:
                raise RestfoolException(
                    f"🚨 Breaking change in '{record.name}.{name}': "
                    f"type changed from '{old_attr.type}' to '{new_attr.type}'."
                )

            # Optionality changes
            old_optional = getattr(old_attr, "optional", False)
            new_optional = getattr(new_attr, "optional", False)

            if not old_optional and new_optional:
                print(f"Non-breaking: '{record.name}.{name}' is now optional.")
            elif old_optional and not new_optional:
                raise RestfoolException(
                    f"🚨 Breaking change in '{record.name}.{name}': "
                    f"changed from optional → required."
                )

        # Detect added fields
        for name in new_attrs:
            if name not in old_attrs:
                new_attr = new_attrs[name]
                if getattr(new_attr, "optional", False):
                    print(f"✅ Added optional field '{record.name}.{name}'")
                else:
                    raise RestfoolException(
                        f"🚨 Breaking change: new required field '{record.name}.{name}' added."
                    )


def generate_pydantic_from_yaml(
    yaml_path: Path 
) -> None:
    
    yaml_string = None
    with open(yaml_path, "r") as f:
        yaml_string = f.read()

    records = convert_yaml_to_record_objects(yaml_string)


    compatibility_checker(records)

    
    RESTFOOL_OUTPUT = os.path.join(BASE_DIR, "restfool_output")

    if os.path.exists(RESTFOOL_OUTPUT):
        shutil.rmtree(RESTFOOL_OUTPUT)

    os.mkdir(RESTFOOL_OUTPUT)


    TEMPLATE_FOLDER = Path(os.path.join(BASE_DIR, "templates"))

    jinja_environment = Environment(loader=FileSystemLoader(TEMPLATE_FOLDER))

    for record in records:
        output_template = jinja_environment.get_template("output.j2")
        rendered_output = output_template.render(record_name=record.name, includes_datetime_field=record.includes_datetime_field, attributes=record.attributes)

        with open(os.path.join(RESTFOOL_OUTPUT, f"{record.name}.py"), "w") as f:
            f.write(rendered_output)


    # Track Changes
    TRACKER_OUTPUT = os.path.join(BASE_DIR, "tracker")
    if not os.path.exists(TRACKER_OUTPUT):
        os.mkdir(TRACKER_OUTPUT)

    
    now = datetime.now()

    # Write updated schema file to tracker
    new_tracker_filename = generate_tracker_filename(now)

    build_tracker_data: dict[str, Any] = {"records": {}}

    for record in records:
        record_dict: dict[str, List[AttributeDict]] = {"attributes": []}
        for attr in record.attributes:
            attr_data = {attr.name: {"type": attr.type}}
            if attr.optional:
                attr_data[attr.name]["optional"] = True
            if attr.default is not None:
                attr_data[attr.name]["default"] = attr.default
            if attr.deprecated:
                attr_data[attr.name]["deprecated"] = True

            record_dict["attributes"].append(attr_data)
        build_tracker_data["records"][record.name] = record_dict


    with open(os.path.join(TRACKER_OUTPUT, new_tracker_filename), "w") as f:
        f.write(f"# Auto generated tracker file. Do not edit\n# Timestamp: {now}\n")
        yaml.dump(build_tracker_data, f, sort_keys=False, default_flow_style=False)

        

generate_pydantic_from_yaml(Path("schema.yaml"))

